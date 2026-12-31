"""Deterministic, repeatable T11 synthetic enterprise dataset seeder.

Builds additively on the minimal T03 equipment fixture in ``app.db.seed``:
- Preserves all T03 account UUIDs, logins, roles, and configured password hashes.
- Preserves ``DEMO-HEADSET-001`` unallocated and never overwrites user-created rows.
- Uses deterministic UUIDv5 identifiers and UTC timestamps so reruns are idempotent.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import secrets
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.db.initialize import InitSettings, owner_engine
from app.db.models import (
    AccessGrant,
    AccessRule,
    Application,
    Approval,
    Asset,
    EquipmentAllocation,
    EquipmentItem,
    Revision,
    Ticket,
    TicketEvent,
    User,
    UserRole,
)
from app.db.seed import ASSET, HEADSET, MANAGER, REQUESTER, SUPPORT
from app.services.credentials import PASSWORDS
from app.services.priority import calculate_priority

SEED_NAMESPACE = UUID("3b4f9c2a-6e1d-4c8b-9a25-7d0e1f3a5b7c")
BASE_TIME = datetime(2026, 2, 1, 9, 0, tzinfo=UTC)


class SeedCompatibilityError(ValueError):
    """Raised when existing database state is incompatible with new fixture records."""


@dataclass(frozen=True)
class SeedSummary:
    inserted_tickets: int
    skipped_existing_tickets: int
    skipped_existing_entitlements: tuple[str, ...]


def seed_uuid(kind: str, key: str) -> UUID:
    return uuid5(SEED_NAMESPACE, f"{kind}:{key}")


# Enterprise user IDs (preserving the three T03 IDs verbatim).
OPS_SPECIALIST = seed_uuid("user", "ops.specialist")
ENG_MANAGER = seed_uuid("user", "eng.manager")
ENG_DEV = seed_uuid("user", "eng.dev")
ENG_QA = seed_uuid("user", "eng.qa")
FIN_OWNER = seed_uuid("user", "fin.owner")
FIN_ANALYST = seed_uuid("user", "fin.analyst")
IT_LEAD = seed_uuid("user", "it.lead")
SUPPORT_ANALYST = seed_uuid("user", "support.analyst")
MKT_COORDINATOR = seed_uuid("user", "mkt.coordinator")
MKT_ANALYST = seed_uuid("user", "mkt.analyst")
INACTIVE_USER = seed_uuid("user", "inactive.user")

# Equipment item IDs (preserving T03 HEADSET verbatim).
LAPTOP = seed_uuid("equipment_item", "laptop")
MONITOR = seed_uuid("equipment_item", "monitor")
DOCKING_STATION = seed_uuid("equipment_item", "docking station")
ERGONOMIC_KEYBOARD = seed_uuid("equipment_item", "ergonomic keyboard")
WEBCAM = seed_uuid("equipment_item", "webcam")
LEGACY_PROJECTOR = seed_uuid("equipment_item", "legacy projector")

# Application IDs.
APP_ANALYTICS_BI = seed_uuid("application", "Analytics BI")
APP_CODE_REPO = seed_uuid("application", "Code Repository")
APP_CI_PIPELINE = seed_uuid("application", "CI Pipeline")
APP_FINANCE_LEDGER = seed_uuid("application", "Finance Ledger")
APP_CLOUD_ADMIN = seed_uuid("application", "Cloud Admin Console")
APP_CAMPAIGN_STUDIO = seed_uuid("application", "Campaign Studio")
APP_LEGACY_DIRECTORY = seed_uuid("application", "Legacy Directory")


@dataclass(frozen=True)
class UserSpec:
    id: UUID
    login: str
    display_name: str
    department: str
    manager_id: UUID | None
    roles: tuple[str, ...]
    active: bool = True


@dataclass(frozen=True)
class EquipmentSpec:
    id: UUID
    normalized_name: str
    active: bool


@dataclass(frozen=True)
class AssetSpec:
    id: UUID
    asset_tag: str
    item_id: UUID


@dataclass(frozen=True)
class ApplicationSpec:
    id: UUID
    name: str
    active: bool
    owner_id: UUID | None
    read_only_departments: tuple[str, ...]
    edit_departments: tuple[str, ...]


# Managers appear before their direct reports to satisfy the manager_id FK cleanly.
USER_SPECS: tuple[UserSpec, ...] = (
    UserSpec(MANAGER, "demo.manager", "Demo Manager", "Operations", None, ("approver",)),
    UserSpec(REQUESTER, "demo.requester", "Demo Requester", "Operations", MANAGER, ("requester",)),
    UserSpec(SUPPORT, "demo.support", "Demo Support", "IT", None, ("support",)),
    UserSpec(
        OPS_SPECIALIST, "ops.specialist", "Operations Specialist", "Operations", MANAGER, ("requester",)
    ),
    UserSpec(
        ENG_MANAGER,
        "eng.manager",
        "Engineering Manager",
        "Engineering",
        None,
        ("requester", "approver"),
    ),
    UserSpec(ENG_DEV, "eng.dev", "Software Engineer", "Engineering", ENG_MANAGER, ("requester",)),
    UserSpec(ENG_QA, "eng.qa", "QA Engineer", "Engineering", ENG_MANAGER, ("requester",)),
    UserSpec(
        FIN_OWNER,
        "fin.owner",
        "Finance Systems Owner",
        "Finance",
        None,
        ("requester", "approver"),
    ),
    UserSpec(
        FIN_ANALYST, "fin.analyst", "Finance Analyst", "Finance", FIN_OWNER, ("requester",)
    ),
    UserSpec(
        IT_LEAD,
        "it.lead",
        "IT Lead",
        "IT",
        None,
        ("requester", "support", "approver"),
    ),
    UserSpec(
        SUPPORT_ANALYST,
        "support.analyst",
        "Support Analyst",
        "IT",
        IT_LEAD,
        ("requester", "support"),
    ),
    UserSpec(
        MKT_COORDINATOR,
        "mkt.coordinator",
        "Marketing Coordinator",
        "Marketing",
        None,
        ("requester",),
    ),
    UserSpec(
        MKT_ANALYST,
        "mkt.analyst",
        "Marketing Analyst",
        "Marketing",
        MKT_COORDINATOR,
        ("requester",),
    ),
    UserSpec(
        INACTIVE_USER,
        "inactive.user",
        "Inactive Employee",
        "Operations",
        MANAGER,
        ("requester",),
        active=False,
    ),
)

ACTIVE_DEMO_ACCOUNTS: dict[str, UUID] = {
    spec.login: spec.id for spec in USER_SPECS if spec.active
}

USERS_BY_ID: dict[UUID, UserSpec] = {spec.id: spec for spec in USER_SPECS}

EQUIPMENT_SPECS: tuple[EquipmentSpec, ...] = (
    EquipmentSpec(HEADSET, "headset", True),
    EquipmentSpec(LAPTOP, "laptop", True),
    EquipmentSpec(MONITOR, "monitor", True),
    EquipmentSpec(DOCKING_STATION, "docking station", True),
    EquipmentSpec(ERGONOMIC_KEYBOARD, "ergonomic keyboard", True),
    EquipmentSpec(WEBCAM, "webcam", True),
    EquipmentSpec(LEGACY_PROJECTOR, "legacy projector", False),
)

APPLICATION_SPECS: tuple[ApplicationSpec, ...] = (
    ApplicationSpec(
        APP_ANALYTICS_BI,
        "Analytics BI",
        True,
        FIN_OWNER,
        ("Engineering", "Finance", "IT", "Marketing", "Operations"),
        ("Engineering", "Finance"),
    ),
    ApplicationSpec(
        APP_CODE_REPO,
        "Code Repository",
        True,
        ENG_MANAGER,
        ("Engineering", "IT", "Operations"),
        ("Engineering", "IT"),
    ),
    ApplicationSpec(
        APP_CI_PIPELINE,
        "CI Pipeline",
        True,
        ENG_MANAGER,
        ("Engineering", "IT"),
        ("Engineering",),
    ),
    ApplicationSpec(
        APP_FINANCE_LEDGER,
        "Finance Ledger",
        True,
        FIN_OWNER,
        ("Finance", "Operations"),
        ("Finance",),
    ),
    ApplicationSpec(
        APP_CLOUD_ADMIN,
        "Cloud Admin Console",
        True,
        IT_LEAD,
        ("Engineering", "IT"),
        ("IT",),
    ),
    ApplicationSpec(
        APP_CAMPAIGN_STUDIO,
        "Campaign Studio",
        True,
        MKT_COORDINATOR,
        ("Marketing", "Operations"),
        ("Marketing",),
    ),
    ApplicationSpec(
        APP_LEGACY_DIRECTORY,
        "Legacy Directory",
        False,
        IT_LEAD,
        ("IT",),
        (),
    ),
)

APPS_BY_ID: dict[UUID, ApplicationSpec] = {spec.id: spec for spec in APPLICATION_SPECS}


def _build_assets() -> tuple[AssetSpec, ...]:
    items: list[AssetSpec] = [AssetSpec(ASSET, "DEMO-HEADSET-001", HEADSET)]
    ranges = (
        (HEADSET, "EQ-HEADSET", range(2, 9)),
        (LAPTOP, "EQ-LAPTOP", range(1, 9)),
        (MONITOR, "EQ-MONITOR", range(1, 9)),
        (DOCKING_STATION, "EQ-DOCK", range(1, 7)),
        (ERGONOMIC_KEYBOARD, "EQ-KEYB", range(1, 7)),
        (WEBCAM, "EQ-WEBCAM", range(1, 4)),
        (LEGACY_PROJECTOR, "EQ-PROJ", range(1, 2)),
    )
    for item_id, prefix, numbers in ranges:
        for num in numbers:
            tag = f"{prefix}-{num:03d}"
            items.append(AssetSpec(seed_uuid("asset", tag), tag, item_id))
    return tuple(items)


ASSET_SPECS: tuple[AssetSpec, ...] = _build_assets()
ASSETS_BY_TAG: dict[str, AssetSpec] = {asset.asset_tag: asset for asset in ASSET_SPECS}


@dataclass(frozen=True)
class SoftwareTicketSpec:
    key: str
    requester_id: UUID
    support_id: UUID
    status: str
    day_offset: int
    product: str
    symptoms: str
    environment: str | None
    attempted_steps: tuple[str, ...]
    source_ids: tuple[str, ...]
    impact: str | None
    urgency: str | None
    evidence: str | None
    work_note: str | None = None
    resolution_note: str | None = None


@dataclass(frozen=True)
class EquipmentTicketSpec:
    key: str
    requester_id: UUID
    status: str
    day_offset: int
    item_id: UUID
    quantity: int
    justification: str
    impact: str | None
    urgency: str | None
    evidence: str | None
    support_id: UUID | None = None
    allocated_tags: tuple[str, ...] = ()
    rejection_reason: str | None = None
    failure_note: str | None = None
    prior_quantity: int | None = None
    prior_justification: str | None = None


@dataclass(frozen=True)
class AccessTicketSpec:
    key: str
    requester_id: UUID
    status: str
    day_offset: int
    app_id: UUID
    level: str
    justification: str
    impact: str | None
    urgency: str | None
    evidence: str | None
    support_id: UUID | None = None
    rejection_reason: str | None = None
    failure_note: str | None = None
    prior_level: str | None = None
    prior_justification: str | None = None


SOFTWARE_TICKETS: tuple[SoftwareTicketSpec, ...] = (
    # Open (6)
    SoftwareTicketSpec(
        "sw-01",
        REQUESTER,
        SUPPORT,
        "Open",
        1,
        "Desktop Sync Client",
        "Error SYNC-4018 persists after re-authentication and cache reset.",
        "macOS 15.2, Desktop Sync Client 4.8",
        ("Signed out and cleared session cache", "Verified system proxy mode"),
        ("desktop-sync-client-troubleshooting#v1",),
        "individual",
        "degraded",
        "Local workspace folders stopped syncing for this user.",
    ),
    SoftwareTicketSpec(
        "sw-02",
        ENG_DEV,
        IT_LEAD,
        "Open",
        2,
        "Enterprise VPN Client",
        "Workstation certificate rejected on Primary Corporate Gateway.",
        "macOS 15.2, VPN Client 6.1",
        ("Verified automatic network time", "Retried SSO and MFA sign-in"),
        ("vpn-client-connection-troubleshooting#v2",),
        "team",
        "blocked",
        "Engineering release team cannot reach build runners over VPN.",
    ),
    SoftwareTicketSpec(
        "sw-03",
        FIN_ANALYST,
        SUPPORT_ANALYST,
        "Open",
        3,
        "Enterprise Email Client",
        "Mailbox fails to load in both desktop client and web portal.",
        "Windows 11, Email Client 3.4",
        ("Tested web mail portal", "Refreshed OAuth sign-in token"),
        ("email-client-authentication-and-sync#v1",),
        "individual",
        "blocked",
        "Analyst cannot receive quarter-end approval confirmations.",
    ),
    SoftwareTicketSpec(
        "sw-04",
        OPS_SPECIALIST,
        SUPPORT,
        "Open",
        4,
        "Enterprise Calendar App",
        "Blank page persists in private browser window with extensions disabled.",
        "Chrome 132 on macOS",
        ("Performed hard reload", "Cleared Calendar site data", "Tested private window"),
        ("calendar-app-display-and-sync#v1",),
        "individual",
        "degraded",
        "Cannot view scheduled client onboarding sessions.",
    ),
    SoftwareTicketSpec(
        "sw-05",
        IT_LEAD,
        SUPPORT,
        "Open",
        5,
        "Analytics BI",
        "Default 30-day dashboards return HTTP 504 gateway timeout across browsers.",
        "Chrome 132 and Firefox 134",
        ("Reset filters to 30 days", "Verified VPN connection"),
        ("analytics-bi-report-loading-issues#v1",),
        "organization",
        "blocked",
        "All departments are blocked from loading scheduled executive dashboards.",
    ),
    SoftwareTicketSpec(
        "sw-06",
        MKT_ANALYST,
        SUPPORT_ANALYST,
        "Open",
        6,
        "Custom Design Plugin",
        "Export macro crashes immediately on startup with undocumented error.",
        "macOS 15.1",
        ("Restarted workstation", "Reinstalled plugin binary"),
        (),
        None,
        "routine",
        None,
    ),
    # In progress (6)
    SoftwareTicketSpec(
        "sw-07",
        ENG_QA,
        SUPPORT,
        "In progress",
        7,
        "Code Repository",
        "SSH handshake times out while VPN split-tunnel DNS is active.",
        "macOS 15.2, OpenSSH 9.8",
        ("Verified ssh -T output", "Toggled VPN split-tunnel DNS"),
        ("code-repository-git-authentication#v1", "vpn-client-connection-troubleshooting#v2"),
        "individual",
        "blocked",
        "QA engineer cannot pull regression test branches.",
        work_note="Inspecting workstation firewall rules and gateway SSH routes.",
    ),
    SoftwareTicketSpec(
        "sw-08",
        SUPPORT_ANALYST,
        IT_LEAD,
        "In progress",
        8,
        "Single Sign-On",
        "Mobile authenticator device was replaced and MFA enrollment requires reset.",
        "iOS Authenticator App",
        ("Verified automatic clock sync", "Avoided repeated failed attempts"),
        ("sso-login-and-mfa-recovery#v1",),
        "individual",
        "blocked",
        "Support analyst cannot complete MFA login on new handset.",
        work_note="Verifying identity before issuing a fresh MFA enrollment link.",
    ),
    SoftwareTicketSpec(
        "sw-09",
        FIN_OWNER,
        SUPPORT,
        "In progress",
        9,
        "Analytics BI",
        "Data connector returns HTTP 502 on quarterly variance reports.",
        "Chrome 132 on Windows 11",
        ("Reset dashboard filters", "Bypassed browser cache"),
        ("analytics-bi-report-loading-issues#v1",),
        "organization",
        "degraded",
        "All departments across the organization experience intermittent HTTP 502 chart failures in Analytics BI.",
        work_note="Checking BI connector pool metrics and recent schema refresh logs.",
    ),
    SoftwareTicketSpec(
        "sw-10",
        ENG_MANAGER,
        SUPPORT_ANALYST,
        "In progress",
        10,
        "Video Conferencing",
        "Camera privacy toggle locked by workstation policy during client calls.",
        "macOS 15.2, Video Conferencing 5.3",
        ("Closed competing apps", "Restarted Video Conferencing client"),
        ("video-conferencing-audio-and-camera#v1",),
        "individual",
        "degraded",
        "Video feed unavailable during sprint planning reviews.",
        work_note="Reviewing MDM camera permission profile on workstation.",
    ),
    SoftwareTicketSpec(
        "sw-11",
        REQUESTER,
        SUPPORT_ANALYST,
        "In progress",
        11,
        "Enterprise Email Client",
        "Mailbox quota warning persists after purging deleted items folder.",
        "Windows 11, Email Client 3.4",
        ("Unchecked Work Offline", "Removed oversized outbox attachments"),
        ("email-client-authentication-and-sync#v1",),
        "individual",
        "degraded",
        "Unable to send attachments while mailbox quota lock remains active.",
        work_note="Running server-side archive quota recalculation.",
    ),
    SoftwareTicketSpec(
        "sw-12",
        OPS_SPECIALIST,
        IT_LEAD,
        "In progress",
        12,
        "Desktop Sync Client",
        "Device certificate error blocks folder sync across operations workstations.",
        "Windows 11, Desktop Sync Client 4.8",
        ("Signed out and cleared session cache", "Paused and resumed sync"),
        ("desktop-sync-client-troubleshooting#v1",),
        "team",
        "blocked",
        "Operations intake team cannot synchronize shared procedure templates.",
        work_note="Rotating intermediate device certificate chain on affected hosts.",
    ),
    # Resolved (10)
    SoftwareTicketSpec(
        "sw-13",
        REQUESTER,
        SUPPORT,
        "Resolved",
        13,
        "Video Conferencing",
        "USB headset not recognized after docking station firmware update.",
        "macOS 15.1",
        ("Reconnected headset directly", "Checked OS microphone permissions"),
        ("video-conferencing-audio-and-camera#v1",),
        "individual",
        "degraded",
        "Audio output dropped during customer support calls.",
        work_note="Reset USB audio subsystem and updated dock driver.",
        resolution_note="Headset audio input and output verified in test call.",
    ),
    SoftwareTicketSpec(
        "sw-14",
        ENG_DEV,
        SUPPORT_ANALYST,
        "Resolved",
        14,
        "Code Repository",
        "Git credential helper retained revoked token after password rotation.",
        "macOS 15.2, Git 2.47",
        ("Rotated personal access token", "Cleared keychain credential entry"),
        ("code-repository-git-authentication#v1",),
        "individual",
        "blocked",
        "Unable to fetch feature branches from Code Repository.",
        work_note="Cleared stale system-scope Git credential entry.",
        resolution_note="Verified git fetch and push succeeded with new token.",
    ),
    SoftwareTicketSpec(
        "sw-15",
        ENG_QA,
        IT_LEAD,
        "Resolved",
        15,
        "Enterprise VPN Client",
        "Split-tunnel DNS failed to resolve internal CI Pipeline hostnames.",
        "Windows 11, VPN Client 6.1",
        ("Toggled split-tunnel DNS", "Disabled browser private relay extension"),
        ("vpn-client-connection-troubleshooting#v2",),
        "individual",
        "degraded",
        "Internal QA test endpoints failed DNS resolution over VPN.",
        work_note="Reapplied corporate DNS adapter binding order.",
        resolution_note="Confirmed internal DNS lookups resolve cleanly over tunnel.",
    ),
    SoftwareTicketSpec(
        "sw-16",
        FIN_ANALYST,
        SUPPORT,
        "Resolved",
        16,
        "Enterprise Calendar App",
        "Shared Finance review room calendar returned HTTP 500 on refresh.",
        "Chrome 132 on Windows 11",
        ("Toggled shared calendar subscription", "Verified time zone settings"),
        ("calendar-app-display-and-sync#v1",),
        "individual",
        "routine",
        None,
        work_note="Repaired corrupted room subscription metadata on calendar server.",
        resolution_note="Shared Finance room calendar displays accurately.",
    ),
    SoftwareTicketSpec(
        "sw-17",
        OPS_SPECIALIST,
        SUPPORT_ANALYST,
        "Resolved",
        17,
        "Single Sign-On",
        "SSO redirect loop occurred across all internal web portals.",
        "Safari 18 on macOS",
        ("Cleared browser cookies", "Restarted browser session"),
        ("sso-login-and-mfa-recovery#v1",),
        "individual",
        "blocked",
        "Specialist could not sign in to internal dashboards.",
        work_note="Cleared stale federated session record on identity gateway.",
        resolution_note="Fresh SSO login confirmed across internal portals.",
    ),
    SoftwareTicketSpec(
        "sw-18",
        ENG_MANAGER,
        SUPPORT,
        "Resolved",
        18,
        "Desktop Sync Client",
        "Proxy timeout blocked shared engineering architecture folder sync.",
        "macOS 15.2",
        ("Set proxy mode to Use System Proxy", "Paused and resumed sync"),
        ("desktop-sync-client-troubleshooting#v1",),
        "individual",
        "degraded",
        "Architecture specifications did not sync to local workspace.",
        work_note="Removed stale PAC override from network profile.",
        resolution_note="Workspace status returned to Up to date.",
    ),
    SoftwareTicketSpec(
        "sw-19",
        FIN_OWNER,
        IT_LEAD,
        "Resolved",
        19,
        "Enterprise Email Client",
        "OAuth token refresh failed after security baseline update.",
        "Windows 11, Email Client 3.4",
        ("Verified web portal sign-in", "Selected Refresh Sign-In Token"),
        ("email-client-authentication-and-sync#v1",),
        "individual",
        "degraded",
        "Desktop client stopped downloading incoming approval notifications.",
        work_note="Re-registered desktop client OAuth profile under updated policy.",
        resolution_note="Inbox synchronization restored.",
    ),
    SoftwareTicketSpec(
        "sw-20",
        SUPPORT_ANALYST,
        SUPPORT,
        "Resolved",
        20,
        "Analytics BI",
        "Saved filter cache prevented export button from responding.",
        "Chrome 132 on macOS",
        ("Reset filters to default 30-day range", "Disabled script blocker"),
        ("analytics-bi-report-loading-issues#v1",),
        "individual",
        "routine",
        None,
        work_note="Cleared corrupted user view preference entry.",
        resolution_note="Report export verified with default and custom filters.",
    ),
    SoftwareTicketSpec(
        "sw-21",
        MKT_COORDINATOR,
        SUPPORT_ANALYST,
        "Resolved",
        21,
        "Enterprise Calendar App",
        "Recurring campaign review invitations showed one-hour timezone offset.",
        "Chrome 132 on macOS",
        ("Matched regional timezone with OS clock",),
        ("calendar-app-display-and-sync#v1",),
        "individual",
        "routine",
        None,
        work_note="Updated DST rule mapping on recurring series.",
        resolution_note="Confirmed upcoming invitations display in local timezone.",
    ),
    SoftwareTicketSpec(
        "sw-22",
        INACTIVE_USER,
        SUPPORT,
        "Resolved",
        22,
        "Legacy Reporting Add-In",
        "Historical workbook macro stopped loading after spreadsheet update.",
        "Windows 10",
        ("Restarted spreadsheet client",),
        (),
        None,
        "routine",
        None,
        work_note="Installed signed add-in patch prior to account offboarding.",
        resolution_note="Verified report macro loaded cleanly.",
    ),
)

EQUIPMENT_TICKETS: tuple[EquipmentTicketSpec, ...] = (
    # Pending approval (4) — current pending approvals with workflow_consumed_at = None.
    EquipmentTicketSpec(
        "eq-01",
        REQUESTER,
        "Pending approval",
        23,
        MONITOR,
        1,
        "Need an external monitor for daily ticket triage and spreadsheet reconciliation.",
        None,
        "routine",
        None,
    ),
    EquipmentTicketSpec(
        "eq-02",
        OPS_SPECIALIST,
        "Pending approval",
        24,
        DOCKING_STATION,
        1,
        "Current workstation hub fails intermittently and disrupts dual-display setup.",
        "individual",
        "degraded",
        "Workstation peripherals disconnect several times per shift.",
    ),
    EquipmentTicketSpec(
        "eq-03",
        ENG_DEV,
        "Pending approval",
        25,
        LAPTOP,
        2,
        "Need two test laptops for staging environment compatibility verification.",
        "team",
        "blocked",
        "Release team is blocked from running cross-platform integration checks.",
        prior_quantity=1,
        prior_justification="Need one test laptop for local staging verification.",
    ),
    EquipmentTicketSpec(
        "eq-04",
        SUPPORT_ANALYST,
        "Pending approval",
        26,
        ERGONOMIC_KEYBOARD,
        1,
        "Replacement ergonomic keyboard for IT service desk triage station.",
        None,
        "routine",
        None,
    ),
    # Approved (3) — historical completed approval handoffs (workflow_consumed_at set).
    EquipmentTicketSpec(
        "eq-05",
        REQUESTER,
        "Approved",
        27,
        HEADSET,
        1,
        "Spare noise-canceling headset for hybrid customer support shifts.",
        None,
        "routine",
        None,
        support_id=SUPPORT,
    ),
    EquipmentTicketSpec(
        "eq-06",
        ENG_QA,
        "Approved",
        28,
        MONITOR,
        1,
        "Second monitor to inspect automated test logs alongside application views.",
        "individual",
        "degraded",
        "Single laptop display slows down visual regression review.",
        support_id=SUPPORT_ANALYST,
    ),
    EquipmentTicketSpec(
        "eq-07",
        FIN_ANALYST,
        "Approved",
        29,
        DOCKING_STATION,
        1,
        "Desk docking station for finance workstation dual-screen setup.",
        None,
        "routine",
        None,
        support_id=IT_LEAD,
    ),
    # In progress (2)
    EquipmentTicketSpec(
        "eq-08",
        OPS_SPECIALIST,
        "In progress",
        30,
        ERGONOMIC_KEYBOARD,
        1,
        "Ergonomic keyboard to replace failing keys on operations workstation.",
        "individual",
        "degraded",
        "Missing keystrokes slow down daily order entry.",
        support_id=SUPPORT,
    ),
    EquipmentTicketSpec(
        "eq-09",
        ENG_DEV,
        "In progress",
        31,
        LAPTOP,
        1,
        "Replacement engineering laptop for degraded battery and thermal throttling.",
        "individual",
        "degraded",
        "Local compilation tasks stall under thermal throttling.",
        support_id=SUPPORT_ANALYST,
    ),
    # Fulfilled (8) — exact asset allocations matching quantity; DEMO-HEADSET-001 stays available.
    EquipmentTicketSpec(
        "eq-10",
        REQUESTER,
        "Fulfilled",
        32,
        HEADSET,
        1,
        "Primary headset for daily customer service calls.",
        "individual",
        "blocked",
        "Cannot join customer audio calls without a working headset.",
        support_id=SUPPORT,
        allocated_tags=("EQ-HEADSET-002",),
    ),
    EquipmentTicketSpec(
        "eq-11",
        OPS_SPECIALIST,
        "Fulfilled",
        33,
        HEADSET,
        2,
        "Two headsets for shared operations onboarding desks.",
        "team",
        "blocked",
        "Onboarding desk agents cannot take live intake calls.",
        support_id=SUPPORT_ANALYST,
        allocated_tags=("EQ-HEADSET-003", "EQ-HEADSET-004"),
        prior_quantity=1,
        prior_justification="One headset for operations onboarding desk.",
    ),
    EquipmentTicketSpec(
        "eq-12",
        ENG_DEV,
        "Fulfilled",
        34,
        LAPTOP,
        1,
        "Primary development laptop for backend service builds.",
        "individual",
        "blocked",
        "Assigned workstation hardware failed POST diagnostics.",
        support_id=IT_LEAD,
        allocated_tags=("EQ-LAPTOP-001",),
    ),
    EquipmentTicketSpec(
        "eq-13",
        ENG_QA,
        "Fulfilled",
        35,
        LAPTOP,
        2,
        "Two QA test laptops for browser matrix verification.",
        "team",
        "degraded",
        "Shared test devices create queue bottlenecks before release.",
        support_id=SUPPORT,
        allocated_tags=("EQ-LAPTOP-002", "EQ-LAPTOP-003"),
    ),
    EquipmentTicketSpec(
        "eq-14",
        FIN_ANALYST,
        "Fulfilled",
        36,
        MONITOR,
        2,
        "Dual monitors for financial ledger reconciliation and audit review.",
        None,
        "routine",
        None,
        support_id=SUPPORT_ANALYST,
        allocated_tags=("EQ-MONITOR-001", "EQ-MONITOR-002"),
    ),
    EquipmentTicketSpec(
        "eq-15",
        SUPPORT_ANALYST,
        "Fulfilled",
        37,
        WEBCAM,
        3,
        "Three webcams for IT support conference and remote hardware triage rooms.",
        "team",
        "degraded",
        "Support triage rooms lack functioning cameras for remote diagnostics.",
        support_id=SUPPORT,
        allocated_tags=("EQ-WEBCAM-001", "EQ-WEBCAM-002", "EQ-WEBCAM-003"),
    ),
    EquipmentTicketSpec(
        "eq-16",
        ENG_DEV,
        "Fulfilled",
        38,
        DOCKING_STATION,
        2,
        "Two docking stations for engineering lab hot-desk benches.",
        None,
        "routine",
        None,
        support_id=IT_LEAD,
        allocated_tags=("EQ-DOCK-001", "EQ-DOCK-002"),
    ),
    EquipmentTicketSpec(
        "eq-17",
        FIN_ANALYST,
        "Fulfilled",
        39,
        ERGONOMIC_KEYBOARD,
        2,
        "Two ergonomic keyboards for finance closing workstations.",
        None,
        "routine",
        None,
        support_id=SUPPORT,
        allocated_tags=("EQ-KEYB-001", "EQ-KEYB-002"),
    ),
    # Rejected (2)
    EquipmentTicketSpec(
        "eq-18",
        REQUESTER,
        "Rejected",
        40,
        LAPTOP,
        3,
        "Requesting three spare laptops for personal home office backups.",
        None,
        "routine",
        None,
        rejection_reason="Requested quantity exceeds single-workstation standard per employee.",
    ),
    EquipmentTicketSpec(
        "eq-19",
        ENG_QA,
        "Rejected",
        41,
        MONITOR,
        4,
        "Four additional monitors for temporary test desk expansion.",
        None,
        "routine",
        None,
        rejection_reason="Lab bench power and mounting capacity limits each station to two monitors.",
    ),
    # Needs attention (2) — webcam stock is depleted (0 available).
    EquipmentTicketSpec(
        "eq-20",
        OPS_SPECIALIST,
        "Needs attention",
        42,
        WEBCAM,
        2,
        "Two webcams for operations remote training booths.",
        "team",
        "degraded",
        "Training booths currently share a single portable camera.",
        support_id=SUPPORT,
        failure_note="Insufficient inventory: 0 available webcam assets for requested quantity 2.",
    ),
    EquipmentTicketSpec(
        "eq-21",
        SUPPORT_ANALYST,
        "Needs attention",
        43,
        WEBCAM,
        1,
        "Replacement webcam for IT helpdesk troubleshooting desk.",
        "individual",
        "degraded",
        "Current desk camera produces blank video during remote checks.",
        support_id=SUPPORT,
        failure_note="Insufficient inventory: 0 available webcam assets for requested quantity 1.",
    ),
    # Failed (1)
    EquipmentTicketSpec(
        "eq-22",
        FIN_ANALYST,
        "Failed",
        44,
        WEBCAM,
        5,
        "Five webcams for temporary external audit room setup.",
        None,
        "routine",
        None,
        support_id=IT_LEAD,
        failure_note="Unrecoverable: requested webcam stock unavailable before audit window closed.",
    ),
)

ACCESS_TICKETS: tuple[AccessTicketSpec, ...] = (
    # Fulfilled (10) — creates 10 unique access_grants rows.
    AccessTicketSpec(
        "ac-01",
        REQUESTER,
        "Fulfilled",
        45,
        APP_ANALYTICS_BI,
        "read_only",
        "View weekly operations service metrics and ticket throughput dashboards.",
        None,
        "routine",
        None,
    ),
    AccessTicketSpec(
        "ac-02",
        OPS_SPECIALIST,
        "Fulfilled",
        46,
        APP_ANALYTICS_BI,
        "read_only",
        "Monitor operations SLA dashboards during daily shift handovers.",
        None,
        "routine",
        None,
    ),
    AccessTicketSpec(
        "ac-03",
        OPS_SPECIALIST,
        "Fulfilled",
        47,
        APP_FINANCE_LEDGER,
        "read_only",
        "Cross-check vendor invoice status for operations equipment orders.",
        None,
        "routine",
        None,
    ),
    AccessTicketSpec(
        "ac-04",
        ENG_DEV,
        "Fulfilled",
        48,
        APP_CODE_REPO,
        "edit",
        "Commit backend pull requests and manage service release branches.",
        "individual",
        "blocked",
        "Engineer cannot push code changes without repository edit permission.",
        prior_level="read_only",
        prior_justification="Clone backend service repository for onboarding review.",
    ),
    AccessTicketSpec(
        "ac-05",
        ENG_DEV,
        "Fulfilled",
        49,
        APP_CI_PIPELINE,
        "read_only",
        "Inspect build logs and test artifacts for backend pull requests.",
        "individual",
        "degraded",
        "Cannot view failing build traces directly.",
    ),
    AccessTicketSpec(
        "ac-06",
        ENG_QA,
        "Fulfilled",
        50,
        APP_CODE_REPO,
        "read_only",
        "Review pull request diffs and pull integration test suites.",
        None,
        "routine",
        None,
    ),
    AccessTicketSpec(
        "ac-07",
        FIN_ANALYST,
        "Fulfilled",
        51,
        APP_FINANCE_LEDGER,
        "read_only",
        "Review monthly cost-center transactions for variance analysis.",
        None,
        "routine",
        None,
    ),
    AccessTicketSpec(
        "ac-08",
        SUPPORT_ANALYST,
        "Fulfilled",
        52,
        APP_CLOUD_ADMIN,
        "read_only",
        "Inspect service health metrics and incident diagnostics during triage.",
        "individual",
        "degraded",
        "Support analyst cannot check cloud health status during incidents.",
    ),
    AccessTicketSpec(
        "ac-09",
        SUPPORT_ANALYST,
        "Fulfilled",
        53,
        APP_CODE_REPO,
        "read_only",
        "Inspect runbooks and error code definitions during software escalations.",
        None,
        "routine",
        None,
    ),
    AccessTicketSpec(
        "ac-10",
        ENG_MANAGER,
        "Fulfilled",
        54,
        APP_ANALYTICS_BI,
        "edit",
        "Publish engineering reliability and capacity dashboards for quarterly reviews.",
        None,
        "routine",
        None,
    ),
    # Pending approval (4) — workflow_consumed_at = None, recoverable without chat.
    AccessTicketSpec(
        "ac-11",
        REQUESTER,
        "Pending approval",
        55,
        APP_CODE_REPO,
        "read_only",
        "Review published operations automation documentation in Code Repository.",
        None,
        "routine",
        None,
    ),
    AccessTicketSpec(
        "ac-12",
        ENG_DEV,
        "Pending approval",
        56,
        APP_CI_PIPELINE,
        "edit",
        "Update deployment pipeline workflow stages for release automation.",
        "team",
        "degraded",
        "Pipeline configuration updates currently wait on manual handoffs.",
        prior_level="edit",
        prior_justification="Modify CI build configuration.",
    ),
    AccessTicketSpec(
        "ac-13",
        FIN_ANALYST,
        "Pending approval",
        57,
        APP_FINANCE_LEDGER,
        "edit",
        "Post approved month-end accrual adjustments in Finance Ledger.",
        "individual",
        "blocked",
        "Month-end close journal entry is blocked pending edit permission.",
    ),
    AccessTicketSpec(
        "ac-14",
        ENG_QA,
        "Pending approval",
        58,
        APP_CLOUD_ADMIN,
        "read_only",
        "Verify staging deployment health and log streams during release testing.",
        None,
        "routine",
        None,
    ),
    # Approved (2) — unfinished access grant handoffs awaiting T15 execution.
    AccessTicketSpec(
        "ac-15",
        ENG_QA,
        "Approved",
        59,
        APP_CI_PIPELINE,
        "read_only",
        "Inspect automated test pipeline runs and coverage reports.",
        None,
        "routine",
        None,
    ),
    AccessTicketSpec(
        "ac-16",
        IT_LEAD,
        "Approved",
        60,
        APP_ANALYTICS_BI,
        "read_only",
        "Review cross-department service desk SLA and incident trend reports.",
        None,
        "routine",
        None,
    ),
    # Rejected (3)
    AccessTicketSpec(
        "ac-17",
        ENG_QA,
        "Rejected",
        61,
        APP_ANALYTICS_BI,
        "edit",
        "Edit executive financial dashboards for QA visibility.",
        None,
        "routine",
        None,
        rejection_reason="Edit access is reserved for report authors; request read_only instead.",
    ),
    AccessTicketSpec(
        "ac-18",
        SUPPORT_ANALYST,
        "Rejected",
        62,
        APP_CODE_REPO,
        "edit",
        "Direct push access to production application repositories.",
        None,
        "routine",
        None,
        rejection_reason="Write access is restricted to designated release maintainers.",
    ),
    AccessTicketSpec(
        "ac-19",
        ENG_DEV,
        "Rejected",
        63,
        APP_ANALYTICS_BI,
        "edit",
        "Temporary edit permissions to test custom BI chart layouts.",
        None,
        "routine",
        None,
        rejection_reason="Business justification did not identify an approved reporting deliverable.",
    ),
    # Needs attention (2) — failed/unconfirmed grant execution assigned to IT Support.
    AccessTicketSpec(
        "ac-20",
        OPS_SPECIALIST,
        "Needs attention",
        64,
        APP_CODE_REPO,
        "read_only",
        "Read access to shared operations procedure repository.",
        "individual",
        "degraded",
        "Cannot access runbook templates until grant reconciliation completes.",
        support_id=SUPPORT,
        failure_note="Simulated directory timeout before grant verification completed.",
    ),
    AccessTicketSpec(
        "ac-21",
        SUPPORT_ANALYST,
        "Needs attention",
        65,
        APP_CLOUD_ADMIN,
        "edit",
        "Elevated administrative permissions for scheduled maintenance window.",
        "team",
        "degraded",
        "Maintenance automation requires verified Cloud Admin Console edit role.",
        support_id=SUPPORT,
        failure_note="Unconfirmed grant acknowledgement; verify entitlement before retry.",
    ),
    # Failed (1)
    AccessTicketSpec(
        "ac-22",
        MKT_ANALYST,
        "Failed",
        66,
        APP_ANALYTICS_BI,
        "read_only",
        "Read-only access to archived campaign performance dashboards.",
        None,
        "routine",
        None,
        support_id=IT_LEAD,
        failure_note="Unrecoverable: legacy campaign workspace retired before grant retry.",
    ),
)


def _event(
    ticket_id: UUID,
    ticket_key: str,
    index: int,
    *,
    rev: int,
    actor_id: UUID | None,
    action: str,
    from_status: str | None,
    to_status: str | None,
    public_note: str | None,
    audit_details: dict,
    occurred_at: datetime,
) -> dict:
    return {
        "id": seed_uuid("event", f"{ticket_key}:{index}"),
        "ticket_id": ticket_id,
        "rev": rev,
        "actor_id": actor_id,
        "action": action,
        "from_status": from_status,
        "to_status": to_status,
        "public_note": public_note,
        "audit_details": audit_details,
        "correlation_id": seed_uuid("correlation", f"{ticket_key}:{index}"),
        "occurred_at": occurred_at,
    }


def _seed_software_ticket(connection, spec: SoftwareTicketSpec) -> None:
    ticket_id = seed_uuid("ticket", spec.key)
    created_at = BASE_TIME + timedelta(hours=spec.day_offset * 6)
    assessment = calculate_priority(
        spec.impact, spec.urgency, spec.evidence, created_at=created_at
    )
    version = {"Open": 1, "In progress": 2, "Resolved": 3}[spec.status]
    updated_at = created_at + timedelta(hours=version * 2)

    inserted = connection.execute(
        insert(Ticket)
        .values(
            id=ticket_id,
            requester_id=spec.requester_id,
            conversation_id=None,
            draft_version=None,
            category="software",
            status=spec.status,
            current_rev=1,
            version=version,
            support_id=spec.support_id,
            fulfillment_started_at=None,
            created_at=created_at,
            updated_at=updated_at,
        )
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(Ticket.id)
    ).scalar_one_or_none()
    if inserted is None:
        return

    connection.execute(
        insert(Revision).values(
            ticket_id=ticket_id,
            rev=1,
            category="software",
            author_id=spec.requester_id,
            created_at=created_at,
            reported_impact=assessment.reported_impact,
            reported_urgency=assessment.reported_urgency,
            priority_evidence=assessment.priority_evidence,
            policy_version=assessment.policy_version,
            priority=assessment.priority,
            response_due_at=assessment.response_due_at,
            disposition_due_at=assessment.disposition_due_at,
            product=spec.product,
            symptoms=spec.symptoms,
            environment=spec.environment,
            attempted_steps=list(spec.attempted_steps),
            source_ids=list(spec.source_ids),
            item_id=None,
            quantity=None,
            justification=None,
            app_id=None,
            level=None,
        )
    )

    events = [
        _event(
            ticket_id,
            spec.key,
            1,
            rev=1,
            actor_id=spec.requester_id,
            action="created",
            from_status=None,
            to_status="Open",
            public_note=f"Escalated {spec.product} support request.",
            audit_details={"source": "seed_enterprise", "category": "software"},
            occurred_at=created_at,
        ),
        _event(
            ticket_id,
            spec.key,
            2,
            rev=1,
            actor_id=None,
            action="assigned",
            from_status="Open",
            to_status="Open",
            public_note="Assigned to IT Support.",
            audit_details={"support_id": str(spec.support_id)},
            occurred_at=created_at + timedelta(minutes=2),
        ),
    ]
    if spec.status in {"In progress", "Resolved"}:
        events.append(
            _event(
                ticket_id,
                spec.key,
                3,
                rev=1,
                actor_id=spec.support_id,
                action="started",
                from_status="Open",
                to_status="In progress",
                public_note="Support investigation started.",
                audit_details={"support_id": str(spec.support_id)},
                occurred_at=created_at + timedelta(hours=2),
            )
        )
        if spec.work_note:
            events.append(
                _event(
                    ticket_id,
                    spec.key,
                    4,
                    rev=1,
                    actor_id=spec.support_id,
                    action="work_recorded",
                    from_status="In progress",
                    to_status="In progress",
                    public_note=spec.work_note,
                    audit_details={"support_id": str(spec.support_id)},
                    occurred_at=created_at + timedelta(hours=3),
                )
            )
    if spec.status == "Resolved":
        events.append(
            _event(
                ticket_id,
                spec.key,
                5,
                rev=1,
                actor_id=spec.support_id,
                action="resolved",
                from_status="In progress",
                to_status="Resolved",
                public_note=spec.resolution_note or "Issue resolved and verified.",
                audit_details={"support_id": str(spec.support_id)},
                occurred_at=updated_at,
            )
        )
    connection.execute(insert(TicketEvent), events)


def _seed_equipment_ticket(connection, spec: EquipmentTicketSpec, *, approver_id: UUID) -> bool:
    ticket_id = seed_uuid("ticket", spec.key)

    created_at = BASE_TIME + timedelta(hours=spec.day_offset * 6)
    has_prior_rev = spec.prior_quantity is not None
    current_rev = 2 if has_prior_rev else 1
    assessment = calculate_priority(
        spec.impact, spec.urgency, spec.evidence, created_at=created_at
    )

    version_map = {
        "Pending approval": 2 if has_prior_rev else 1,
        "Approved": 2 + (1 if has_prior_rev else 0),
        "Rejected": 2 + (1 if has_prior_rev else 0),
        "In progress": 3 + (1 if has_prior_rev else 0),
        "Fulfilled": 4 + (1 if has_prior_rev else 0),
        "Needs attention": 4 + (1 if has_prior_rev else 0),
        "Failed": 5 + (1 if has_prior_rev else 0),
    }
    version = version_map[spec.status]
    decision = (
        "pending"
        if spec.status == "Pending approval"
        else ("rejected" if spec.status == "Rejected" else "approved")
    )
    decided_at = None if decision == "pending" else created_at + timedelta(hours=2)
    # Mark all historical completed equipment decisions consumed so ApprovalRecovery skips them.
    consumed_at = None if decided_at is None else decided_at + timedelta(minutes=1)
    fulfillment_started_at = (
        created_at + timedelta(hours=4)
        if spec.status in {"In progress", "Fulfilled", "Needs attention", "Failed"}
        else None
    )
    if spec.status == "Pending approval":
        updated_at = created_at + timedelta(minutes=30 if has_prior_rev else 0)
    elif spec.status in {"Approved", "Rejected"}:
        assert decided_at is not None
        updated_at = decided_at
    elif spec.status == "In progress":
        assert fulfillment_started_at is not None
        updated_at = fulfillment_started_at
    elif spec.status == "Needs attention":
        assert fulfillment_started_at is not None
        updated_at = fulfillment_started_at + timedelta(hours=1)
    elif spec.status == "Fulfilled":
        updated_at = created_at + timedelta(hours=6)
    else:
        assert fulfillment_started_at is not None
        updated_at = fulfillment_started_at + timedelta(hours=3)

    inserted = connection.execute(
        insert(Ticket)
        .values(
            id=ticket_id,
            requester_id=spec.requester_id,
            conversation_id=None,
            draft_version=None,
            category="equipment",
            status=spec.status,
            current_rev=current_rev,
            version=version,
            support_id=spec.support_id,
            fulfillment_started_at=fulfillment_started_at,
            created_at=created_at,
            updated_at=updated_at,
        )
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(Ticket.id)
    ).scalar_one_or_none()
    if inserted is None:
        return False

    revisions: list[dict] = []
    if has_prior_rev:
        prior_assessment = calculate_priority(None, "routine", None, created_at=created_at)
        revisions.append(
            {
                "ticket_id": ticket_id,
                "rev": 1,
                "category": "equipment",
                "author_id": spec.requester_id,
                "created_at": created_at,
                "reported_impact": prior_assessment.reported_impact,
                "reported_urgency": prior_assessment.reported_urgency,
                "priority_evidence": prior_assessment.priority_evidence,
                "policy_version": prior_assessment.policy_version,
                "priority": prior_assessment.priority,
                "response_due_at": prior_assessment.response_due_at,
                "disposition_due_at": prior_assessment.disposition_due_at,
                "product": None,
                "symptoms": None,
                "environment": None,
                "attempted_steps": None,
                "source_ids": None,
                "item_id": spec.item_id,
                "quantity": spec.prior_quantity,
                "justification": spec.prior_justification or spec.justification,
                "app_id": None,
                "level": None,
            }
        )
    revisions.append(
        {
            "ticket_id": ticket_id,
            "rev": current_rev,
            "category": "equipment",
            "author_id": spec.requester_id,
            "created_at": created_at + timedelta(minutes=30 if has_prior_rev else 0),
            "reported_impact": assessment.reported_impact,
            "reported_urgency": assessment.reported_urgency,
            "priority_evidence": assessment.priority_evidence,
            "policy_version": assessment.policy_version,
            "priority": assessment.priority,
            "response_due_at": assessment.response_due_at,
            "disposition_due_at": assessment.disposition_due_at,
            "product": None,
            "symptoms": None,
            "environment": None,
            "attempted_steps": None,
            "source_ids": None,
            "item_id": spec.item_id,
            "quantity": spec.quantity,
            "justification": spec.justification,
            "app_id": None,
            "level": None,
        }
    )
    connection.execute(insert(Revision), revisions)

    approvals: list[dict] = []
    events: list[dict] = [
        _event(
            ticket_id,
            spec.key,
            1,
            rev=1,
            actor_id=spec.requester_id,
            action="created",
            from_status=None,
            to_status="Pending approval",
            public_note="Equipment request submitted for Direct Manager approval.",
            audit_details={"source": "seed_enterprise", "category": "equipment"},
            occurred_at=created_at,
        )
    ]

    if has_prior_rev:
        prior_approval_id = seed_uuid("approval", f"{spec.key}:rev1")
        inv_time = created_at + timedelta(minutes=30)
        approvals.append(
            {
                "id": prior_approval_id,
                "ticket_id": ticket_id,
                "rev": 1,
                "approver_id": approver_id,
                "decision": "pending",
                "reason": None,
                "decided_at": None,
                "invalidated_at": inv_time,
                "workflow_consumed_at": None,
            }
        )
        events.extend(
            [
                _event(
                    ticket_id,
                    spec.key,
                    2,
                    rev=1,
                    actor_id=None,
                    action="approval_requested",
                    from_status="Pending approval",
                    to_status="Pending approval",
                    public_note="Approval requested from Direct Manager.",
                    audit_details={"approval_id": str(prior_approval_id), "approver_id": str(approver_id)},
                    occurred_at=created_at + timedelta(minutes=1),
                ),
                _event(
                    ticket_id,
                    spec.key,
                    3,
                    rev=1,
                    actor_id=spec.requester_id,
                    action="invalidated",
                    from_status="Pending approval",
                    to_status="Pending approval",
                    public_note="Previous approval invalidated due to material request revision.",
                    audit_details={"approval_id": str(prior_approval_id)},
                    occurred_at=inv_time,
                ),
                _event(
                    ticket_id,
                    spec.key,
                    4,
                    rev=2,
                    actor_id=spec.requester_id,
                    action="revised",
                    from_status="Pending approval",
                    to_status="Pending approval",
                    public_note="Request revised to updated quantity and justification.",
                    audit_details={"previous_rev": 1, "new_rev": 2},
                    occurred_at=inv_time + timedelta(seconds=10),
                ),
            ]
        )

    current_approval_id = seed_uuid("approval", f"{spec.key}:rev{current_rev}")

    approvals.append(
        {
            "id": current_approval_id,
            "ticket_id": ticket_id,
            "rev": current_rev,
            "approver_id": approver_id,
            "decision": decision,
            "reason": spec.rejection_reason if decision == "rejected" else None,
            "decided_at": decided_at,
            "invalidated_at": None,
            "workflow_consumed_at": consumed_at,
        }
    )
    connection.execute(insert(Approval), approvals)

    events.append(
        _event(
            ticket_id,
            spec.key,
            5,
            rev=current_rev,
            actor_id=None,
            action="approval_requested",
            from_status="Pending approval",
            to_status="Pending approval",
            public_note="Approval requested from Direct Manager.",
            audit_details={"approval_id": str(current_approval_id), "approver_id": str(approver_id)},
            occurred_at=created_at + timedelta(minutes=31 if has_prior_rev else 1),
        )
    )

    if decision == "rejected":
        assert decided_at is not None
        events.append(
            _event(
                ticket_id,
                spec.key,
                6,
                rev=current_rev,
                actor_id=approver_id,
                action="rejected",
                from_status="Pending approval",
                to_status="Rejected",
                public_note=spec.rejection_reason,
                audit_details={"approval_id": str(current_approval_id), "outcome": "rejected"},
                occurred_at=decided_at,
            )
        )
    elif decision == "approved":
        assert decided_at is not None
        assert spec.support_id is not None
        events.extend(
            [
                _event(
                    ticket_id,
                    spec.key,
                    6,
                    rev=current_rev,
                    actor_id=approver_id,
                    action="approved",
                    from_status="Pending approval",
                    to_status="Approved",
                    public_note="Approved by Direct Manager.",
                    audit_details={"approval_id": str(current_approval_id), "outcome": "approved"},
                    occurred_at=decided_at,
                ),
                _event(
                    ticket_id,
                    spec.key,
                    7,
                    rev=current_rev,
                    actor_id=None,
                    action="assigned",
                    from_status="Approved",
                    to_status="Approved",
                    public_note="Assigned to IT Support for equipment fulfillment.",
                    audit_details={"support_id": str(spec.support_id), "outcome": "assigned"},
                    occurred_at=decided_at + timedelta(microseconds=1),
                ),
            ]
        )

    if spec.status in {"In progress", "Fulfilled", "Needs attention", "Failed"}:
        assert fulfillment_started_at is not None
        events.append(
            _event(
                ticket_id,
                spec.key,
                8,
                rev=current_rev,
                actor_id=spec.support_id,
                action="started",
                from_status="Approved",
                to_status="In progress",
                public_note="Equipment fulfillment started.",
                audit_details={"support_id": str(spec.support_id)},
                occurred_at=fulfillment_started_at,
            )
        )

    if spec.status == "Fulfilled":
        assert len(spec.allocated_tags) == spec.quantity
        allocations = []
        for tag in spec.allocated_tags:
            asset = ASSETS_BY_TAG[tag]
            assert asset.item_id == spec.item_id
            allocations.append(
                {
                    "asset_id": asset.id,
                    "item_id": spec.item_id,
                    "requester_id": spec.requester_id,
                    "ticket_id": ticket_id,
                    "rev": current_rev,
                    "allocated_at": updated_at,
                }
            )
        connection.execute(insert(EquipmentAllocation), allocations)
        events.extend(
            [
                _event(
                    ticket_id,
                    spec.key,
                    9,
                    rev=current_rev,
                    actor_id=spec.support_id,
                    action="fulfillment_attempted",
                    from_status="In progress",
                    to_status="In progress",
                    public_note="Verified inventory availability and allocated assets.",
                    audit_details={"allocated_asset_tags": list(spec.allocated_tags)},
                    occurred_at=updated_at - timedelta(minutes=1),
                ),
                _event(
                    ticket_id,
                    spec.key,
                    10,
                    rev=current_rev,
                    actor_id=spec.support_id,
                    action="fulfilled",
                    from_status="In progress",
                    to_status="Fulfilled",
                    public_note=f"Allocated equipment: {', '.join(spec.allocated_tags)}.",
                    audit_details={"allocated_asset_tags": list(spec.allocated_tags)},
                    occurred_at=updated_at,
                ),
            ]
        )
    elif spec.status in {"Needs attention", "Failed"}:
        assert fulfillment_started_at is not None
        na_time = fulfillment_started_at + timedelta(hours=1)
        events.extend(
            [
                _event(
                    ticket_id,
                    spec.key,
                    9,
                    rev=current_rev,
                    actor_id=spec.support_id,
                    action="fulfillment_attempted",
                    from_status="In progress",
                    to_status="In progress",
                    public_note="Checked inventory for requested equipment.",
                    audit_details={"outcome": "insufficient_inventory"},
                    occurred_at=na_time - timedelta(minutes=1),
                ),
                _event(
                    ticket_id,
                    spec.key,
                    10,
                    rev=current_rev,
                    actor_id=spec.support_id,
                    action="needs_attention",
                    from_status="In progress",
                    to_status="Needs attention",
                    public_note=spec.failure_note or "Insufficient inventory; follow-up required.",
                    audit_details={"reason": "insufficient_inventory"},
                    occurred_at=na_time,
                ),
            ]
        )
        if spec.status == "Failed":
            events.append(
                _event(
                    ticket_id,
                    spec.key,
                    11,
                    rev=current_rev,
                    actor_id=spec.support_id,
                    action="failed",
                    from_status="Needs attention",
                    to_status="Failed",
                    public_note=spec.failure_note or "Closed as unrecoverable.",
                    audit_details={"outcome": "failed"},
                    occurred_at=updated_at,
                )
            )

    connection.execute(insert(TicketEvent), events)
    return True


def _seed_access_ticket(connection, spec: AccessTicketSpec, *, approver_id: UUID) -> bool:
    ticket_id = seed_uuid("ticket", spec.key)
    app = APPS_BY_ID[spec.app_id]

    created_at = BASE_TIME + timedelta(hours=spec.day_offset * 6)
    has_prior_rev = spec.prior_level is not None
    current_rev = 2 if has_prior_rev else 1
    assessment = calculate_priority(
        spec.impact, spec.urgency, spec.evidence, created_at=created_at
    )

    version_map = {
        "Pending approval": 2 if has_prior_rev else 1,
        "Approved": 2 + (1 if has_prior_rev else 0),
        "Rejected": 2 + (1 if has_prior_rev else 0),
        "Fulfilled": 4 + (1 if has_prior_rev else 0),
        "Needs attention": 4 + (1 if has_prior_rev else 0),
        "Failed": 5 + (1 if has_prior_rev else 0),
    }
    version = version_map[spec.status]
    decision = (
        "pending"
        if spec.status == "Pending approval"
        else ("rejected" if spec.status == "Rejected" else "approved")
    )
    decided_at = None if decision == "pending" else created_at + timedelta(hours=2)
    # Mark historical completed access handoffs consumed; leave pending and unfinished Approved
    # access decisions unconsumed so recovery and T15 execution remain compatible.
    consumed_at = (
        None
        if spec.status in {"Pending approval", "Approved"}
        else (decided_at + timedelta(minutes=1) if decided_at is not None else None)
    )
    fulfillment_started_at = (
        created_at + timedelta(hours=3)
        if spec.status in {"Fulfilled", "Needs attention", "Failed"}
        else None
    )
    if spec.status == "Pending approval":
        updated_at = created_at + timedelta(minutes=30 if has_prior_rev else 0)
    elif spec.status in {"Approved", "Rejected"}:
        assert decided_at is not None
        updated_at = decided_at
    elif spec.status == "Needs attention":
        assert fulfillment_started_at is not None
        updated_at = fulfillment_started_at + timedelta(hours=1)
    elif spec.status == "Fulfilled":
        updated_at = created_at + timedelta(hours=6)
    else:
        assert fulfillment_started_at is not None
        updated_at = fulfillment_started_at + timedelta(hours=3)

    inserted = connection.execute(
        insert(Ticket)
        .values(
            id=ticket_id,
            requester_id=spec.requester_id,
            conversation_id=None,
            draft_version=None,
            category="access",
            status=spec.status,
            current_rev=current_rev,
            version=version,
            support_id=spec.support_id,
            fulfillment_started_at=fulfillment_started_at,
            created_at=created_at,
            updated_at=updated_at,
        )
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(Ticket.id)
    ).scalar_one_or_none()
    if inserted is None:
        return False

    revisions: list[dict] = []
    if has_prior_rev:
        prior_assessment = calculate_priority(None, "routine", None, created_at=created_at)
        revisions.append(
            {
                "ticket_id": ticket_id,
                "rev": 1,
                "category": "access",
                "author_id": spec.requester_id,
                "created_at": created_at,
                "reported_impact": prior_assessment.reported_impact,
                "reported_urgency": prior_assessment.reported_urgency,
                "priority_evidence": prior_assessment.priority_evidence,
                "policy_version": prior_assessment.policy_version,
                "priority": prior_assessment.priority,
                "response_due_at": prior_assessment.response_due_at,
                "disposition_due_at": prior_assessment.disposition_due_at,
                "product": None,
                "symptoms": None,
                "environment": None,
                "attempted_steps": None,
                "source_ids": None,
                "item_id": None,
                "quantity": None,
                "justification": spec.prior_justification or spec.justification,
                "app_id": spec.app_id,
                "level": spec.prior_level,
            }
        )
    revisions.append(
        {
            "ticket_id": ticket_id,
            "rev": current_rev,
            "category": "access",
            "author_id": spec.requester_id,
            "created_at": created_at + timedelta(minutes=30 if has_prior_rev else 0),
            "reported_impact": assessment.reported_impact,
            "reported_urgency": assessment.reported_urgency,
            "priority_evidence": assessment.priority_evidence,
            "policy_version": assessment.policy_version,
            "priority": assessment.priority,
            "response_due_at": assessment.response_due_at,
            "disposition_due_at": assessment.disposition_due_at,
            "product": None,
            "symptoms": None,
            "environment": None,
            "attempted_steps": None,
            "source_ids": None,
            "item_id": None,
            "quantity": None,
            "justification": spec.justification,
            "app_id": spec.app_id,
            "level": spec.level,
        }
    )
    connection.execute(insert(Revision), revisions)

    approvals: list[dict] = []
    events: list[dict] = [
        _event(
            ticket_id,
            spec.key,
            1,
            rev=1,
            actor_id=spec.requester_id,
            action="created",
            from_status=None,
            to_status="Pending approval",
            public_note=f"Application access request for {app.name} submitted.",
            audit_details={"source": "seed_enterprise", "category": "access"},
            occurred_at=created_at,
        )
    ]

    if has_prior_rev:
        prior_approval_id = seed_uuid("approval", f"{spec.key}:rev1")
        inv_time = created_at + timedelta(minutes=30)
        approvals.append(
            {
                "id": prior_approval_id,
                "ticket_id": ticket_id,
                "rev": 1,
                "approver_id": approver_id,
                "decision": "pending",
                "reason": None,
                "decided_at": None,
                "invalidated_at": inv_time,
                "workflow_consumed_at": None,
            }
        )
        events.extend(
            [
                _event(
                    ticket_id,
                    spec.key,
                    2,
                    rev=1,
                    actor_id=None,
                    action="approval_requested",
                    from_status="Pending approval",
                    to_status="Pending approval",
                    public_note="Approval requested from Application Owner.",
                    audit_details={"approval_id": str(prior_approval_id), "approver_id": str(approver_id)},
                    occurred_at=created_at + timedelta(minutes=1),
                ),
                _event(
                    ticket_id,
                    spec.key,
                    3,
                    rev=1,
                    actor_id=spec.requester_id,
                    action="invalidated",
                    from_status="Pending approval",
                    to_status="Pending approval",
                    public_note="Previous approval invalidated due to material request revision.",
                    audit_details={"approval_id": str(prior_approval_id)},
                    occurred_at=inv_time,
                ),
                _event(
                    ticket_id,
                    spec.key,
                    4,
                    rev=2,
                    actor_id=spec.requester_id,
                    action="revised",
                    from_status="Pending approval",
                    to_status="Pending approval",
                    public_note="Request revised with updated access details.",
                    audit_details={"previous_rev": 1, "new_rev": 2},
                    occurred_at=inv_time + timedelta(seconds=10),
                ),
            ]
        )

    current_approval_id = seed_uuid("approval", f"{spec.key}:rev{current_rev}")

    approvals.append(
        {
            "id": current_approval_id,
            "ticket_id": ticket_id,
            "rev": current_rev,
            "approver_id": approver_id,
            "decision": decision,
            "reason": spec.rejection_reason if decision == "rejected" else None,
            "decided_at": decided_at,
            "invalidated_at": None,
            "workflow_consumed_at": consumed_at,
        }
    )
    connection.execute(insert(Approval), approvals)

    events.append(
        _event(
            ticket_id,
            spec.key,
            5,
            rev=current_rev,
            actor_id=None,
            action="approval_requested",
            from_status="Pending approval",
            to_status="Pending approval",
            public_note="Approval requested from Application Owner.",
            audit_details={"approval_id": str(current_approval_id), "approver_id": str(approver_id)},
            occurred_at=created_at + timedelta(minutes=31 if has_prior_rev else 1),
        )
    )

    if decision == "rejected":
        assert decided_at is not None
        events.append(
            _event(
                ticket_id,
                spec.key,
                6,
                rev=current_rev,
                actor_id=approver_id,
                action="rejected",
                from_status="Pending approval",
                to_status="Rejected",
                public_note=spec.rejection_reason,
                audit_details={"approval_id": str(current_approval_id), "outcome": "rejected"},
                occurred_at=decided_at,
            )
        )
    elif decision == "approved":
        assert decided_at is not None
        events.append(
            _event(
                ticket_id,
                spec.key,
                6,
                rev=current_rev,
                actor_id=approver_id,
                action="approved",
                from_status="Pending approval",
                to_status="Approved",
                public_note="Approved by Application Owner.",
                audit_details={"approval_id": str(current_approval_id), "outcome": "approved"},
                occurred_at=decided_at,
            )
        )

    if spec.status == "Fulfilled":
        assert fulfillment_started_at is not None
        connection.execute(
            insert(AccessGrant).values(
                ticket_id=ticket_id,
                rev=current_rev,
                requester_id=spec.requester_id,
                app_id=spec.app_id,
                level=spec.level,
                granted_at=updated_at,
            )
        )
        events.extend(
            [
                _event(
                    ticket_id,
                    spec.key,
                    7,
                    rev=current_rev,
                    actor_id=None,
                    action="started",
                    from_status="Approved",
                    to_status="In progress",
                    public_note="Simulated access grant execution started.",
                    audit_details={"app_id": str(spec.app_id), "level": spec.level},
                    occurred_at=fulfillment_started_at,
                ),
                _event(
                    ticket_id,
                    spec.key,
                    8,
                    rev=current_rev,
                    actor_id=None,
                    action="fulfillment_attempted",
                    from_status="In progress",
                    to_status="In progress",
                    public_note="Recorded simulated entitlement grant.",
                    audit_details={"app_id": str(spec.app_id), "level": spec.level},
                    occurred_at=updated_at - timedelta(minutes=1),
                ),
                _event(
                    ticket_id,
                    spec.key,
                    9,
                    rev=current_rev,
                    actor_id=None,
                    action="fulfilled",
                    from_status="In progress",
                    to_status="Fulfilled",
                    public_note=f"Granted {spec.level} access to {app.name}.",
                    audit_details={"app_id": str(spec.app_id), "level": spec.level},
                    occurred_at=updated_at,
                ),
            ]
        )
    elif spec.status in {"Needs attention", "Failed"}:
        assert fulfillment_started_at is not None
        assert spec.support_id is not None
        na_time = fulfillment_started_at + timedelta(hours=1)
        events.extend(
            [
                _event(
                    ticket_id,
                    spec.key,
                    7,
                    rev=current_rev,
                    actor_id=None,
                    action="started",
                    from_status="Approved",
                    to_status="In progress",
                    public_note="Simulated access grant execution started.",
                    audit_details={"app_id": str(spec.app_id), "level": spec.level},
                    occurred_at=fulfillment_started_at,
                ),
                _event(
                    ticket_id,
                    spec.key,
                    8,
                    rev=current_rev,
                    actor_id=None,
                    action="fulfillment_attempted",
                    from_status="In progress",
                    to_status="In progress",
                    public_note="Access grant attempt did not confirm entitlement.",
                    audit_details={"outcome": "unconfirmed"},
                    occurred_at=na_time - timedelta(minutes=1),
                ),
                _event(
                    ticket_id,
                    spec.key,
                    9,
                    rev=current_rev,
                    actor_id=None,
                    action="needs_attention",
                    from_status="In progress",
                    to_status="Needs attention",
                    public_note=spec.failure_note or "Grant requires IT Support verification.",
                    audit_details={"support_id": str(spec.support_id)},
                    occurred_at=na_time,
                ),
                _event(
                    ticket_id,
                    spec.key,
                    10,
                    rev=current_rev,
                    actor_id=None,
                    action="assigned",
                    from_status="Needs attention",
                    to_status="Needs attention",
                    public_note="Assigned to IT Support for reconciliation.",
                    audit_details={"support_id": str(spec.support_id)},
                    occurred_at=na_time + timedelta(minutes=1),
                ),
            ]
        )
        if spec.status == "Failed":
            events.append(
                _event(
                    ticket_id,
                    spec.key,
                    11,
                    rev=current_rev,
                    actor_id=spec.support_id,
                    action="failed",
                    from_status="Needs attention",
                    to_status="Failed",
                    public_note=spec.failure_note or "Closed as unrecoverable.",
                    audit_details={"outcome": "failed"},
                    occurred_at=updated_at,
                )
            )

    connection.execute(insert(TicketEvent), events)
    return True


def _validate_and_plan_new_tickets(
    connection,
) -> tuple[
    list[SoftwareTicketSpec],
    list[tuple[EquipmentTicketSpec, UUID]],
    list[tuple[AccessTicketSpec, UUID]],
    int,
    list[str],
]:
    """Validate stored organizational authority, roles, and catalog rules before writing new fixtures."""
    stored_users = {
        row.id: row
        for row in connection.execute(
            select(User.id, User.login, User.active, User.department, User.manager_id)
        ).all()
    }
    stored_roles: dict[UUID, set[str]] = {uid: set() for uid in stored_users}
    for user_id, role in connection.execute(select(UserRole.user_id, UserRole.role)).all():
        stored_roles.setdefault(user_id, set()).add(role)

    stored_items = {
        row.id: row
        for row in connection.execute(select(EquipmentItem.id, EquipmentItem.active)).all()
    }
    stored_assets = {
        row.id: row
        for row in connection.execute(select(Asset.id, Asset.item_id)).all()
    }
    allocated_assets = set(connection.scalars(select(EquipmentAllocation.asset_id)).all())

    stored_apps = {
        row.id: row
        for row in connection.execute(
            select(Application.id, Application.active, Application.owner_id)
        ).all()
    }
    stored_rules = set(
        connection.execute(
            select(AccessRule.app_id, AccessRule.level, AccessRule.department)
        ).all()
    )
    existing_tickets = set(connection.scalars(select(Ticket.id)).all())
    stored_grants = set(
        connection.execute(
            select(AccessGrant.requester_id, AccessGrant.app_id, AccessGrant.level)
        ).all()
    )

    conflicts: list[str] = []
    skipped_existing = 0
    skipped_entitlements: list[str] = []

    new_sw: list[SoftwareTicketSpec] = []
    for sw_spec in SOFTWARE_TICKETS:
        if seed_uuid("ticket", sw_spec.key) in existing_tickets:
            skipped_existing += 1
            continue
        req = stored_users.get(sw_spec.requester_id)
        if req is None:
            conflicts.append(f"{sw_spec.key}: requester record missing")
            continue
        if sw_spec.status != "Resolved" and (
            not req.active or "requester" not in stored_roles.get(req.id, set())
        ):
            conflicts.append(f"{sw_spec.key}: requester is inactive or lacks requester role")
            continue
        sup = stored_users.get(sw_spec.support_id)
        if (
            sup is None
            or sup.id == sw_spec.requester_id
            or not sup.active
            or "support" not in stored_roles.get(sup.id, set())
        ):
            conflicts.append(f"{sw_spec.key}: assigned support user is ineligible")
            continue
        new_sw.append(sw_spec)

    new_eq: list[tuple[EquipmentTicketSpec, UUID]] = []
    planned_allocations: set[UUID] = set()
    for eq_spec in EQUIPMENT_TICKETS:
        if seed_uuid("ticket", eq_spec.key) in existing_tickets:
            skipped_existing += 1
            continue
        req = stored_users.get(eq_spec.requester_id)
        if req is None or not req.active or "requester" not in stored_roles.get(req.id, set()):
            conflicts.append(f"{eq_spec.key}: requester is missing, inactive, or lacks requester role")
            continue
        item = stored_items.get(eq_spec.item_id)
        if item is None or not item.active:
            conflicts.append(f"{eq_spec.key}: equipment item is missing or inactive")
            continue
        expected_manager = USERS_BY_ID[eq_spec.requester_id].manager_id
        actual_manager = req.manager_id
        if actual_manager is None or actual_manager != expected_manager:
            conflicts.append(
                f"{eq_spec.key}: stored Direct Manager conflicts with fixture relationship"
            )
            continue
        mgr = stored_users.get(actual_manager)
        if (
            mgr is None
            or mgr.id == eq_spec.requester_id
            or not mgr.active
            or "approver" not in stored_roles.get(mgr.id, set())
        ):
            conflicts.append(
                f"{eq_spec.key}: stored Direct Manager is inactive, self-assigned, or lacks approver role"
            )
            continue
        if eq_spec.support_id is not None:
            sup = stored_users.get(eq_spec.support_id)
            if (
                sup is None
                or sup.id == eq_spec.requester_id
                or not sup.active
                or "support" not in stored_roles.get(sup.id, set())
            ):
                conflicts.append(f"{eq_spec.key}: assigned support user is ineligible")
                continue
        if eq_spec.status == "Fulfilled":
            asset_conflict = False
            for tag in eq_spec.allocated_tags:
                asset_spec = ASSETS_BY_TAG[tag]
                stored_asset = stored_assets.get(asset_spec.id)
                if (
                    stored_asset is None
                    or stored_asset.item_id != eq_spec.item_id
                    or asset_spec.id in allocated_assets
                    or asset_spec.id in planned_allocations
                ):
                    conflicts.append(f"{eq_spec.key}: required asset {tag} is unavailable or mismatched")
                    asset_conflict = True
                    break
                planned_allocations.add(asset_spec.id)
            if asset_conflict:
                continue
        new_eq.append((eq_spec, actual_manager))

    new_ac: list[tuple[AccessTicketSpec, UUID]] = []
    for ac_spec in ACCESS_TICKETS:
        if seed_uuid("ticket", ac_spec.key) in existing_tickets:
            skipped_existing += 1
            continue
        # Consistently with intake FR-08, skip creating new fulfilled or actionable access fixtures
        # (including Needs attention) when the requester already holds the exact entitlement.
        if (
            ac_spec.status in {"Fulfilled", "Pending approval", "Approved", "Needs attention"}
            and (ac_spec.requester_id, ac_spec.app_id, ac_spec.level) in stored_grants
        ):
            skipped_entitlements.append(ac_spec.key)
            continue
        req = stored_users.get(ac_spec.requester_id)
        if req is None or not req.active or "requester" not in stored_roles.get(req.id, set()):
            conflicts.append(f"{ac_spec.key}: requester is missing, inactive, or lacks requester role")
            continue
        app = stored_apps.get(ac_spec.app_id)
        if app is None or not app.active:
            conflicts.append(f"{ac_spec.key}: application is missing or inactive")
            continue
        expected_owner = APPS_BY_ID[ac_spec.app_id].owner_id
        actual_owner = app.owner_id
        if actual_owner is None or actual_owner != expected_owner:
            conflicts.append(
                f"{ac_spec.key}: stored Application Owner conflicts with fixture relationship"
            )
            continue
        owner = stored_users.get(actual_owner)
        if (
            owner is None
            or owner.id == ac_spec.requester_id
            or not owner.active
            or "approver" not in stored_roles.get(owner.id, set())
        ):
            conflicts.append(
                f"{ac_spec.key}: stored Application Owner is inactive, self-assigned, or lacks approver role"
            )
            continue
        if (ac_spec.app_id, ac_spec.level, req.department) not in stored_rules:
            conflicts.append(
                f"{ac_spec.key}: department access rule for requested level is absent or revoked"
            )
            continue
        if (
            ac_spec.prior_level is not None
            and (ac_spec.app_id, ac_spec.prior_level, req.department) not in stored_rules
        ):
            conflicts.append(
                f"{ac_spec.key}: department access rule for prior revision level is absent or revoked"
            )
            continue
        if ac_spec.support_id is not None:
            sup = stored_users.get(ac_spec.support_id)
            if (
                sup is None
                or sup.id == ac_spec.requester_id
                or not sup.active
                or "support" not in stored_roles.get(sup.id, set())
            ):
                conflicts.append(f"{ac_spec.key}: assigned support user is ineligible")
                continue
        new_ac.append((ac_spec, actual_owner))

    if conflicts:
        detail = "; ".join(conflicts[:5])
        suffix = f" (+{len(conflicts) - 5} more)" if len(conflicts) > 5 else ""
        raise SeedCompatibilityError(
            f"Incompatible existing state for new enterprise fixtures: {detail}{suffix}"
        )

    return new_sw, new_eq, new_ac, skipped_existing, skipped_entitlements


def seed_enterprise(settings: InitSettings) -> SeedSummary:
    """Atomically and idempotently load the T11 synthetic enterprise dataset."""
    with owner_engine(settings) as engine, engine.begin() as connection:
        # Only initialize default roles for newly inserted user parents so later role
        # revocations on existing accounts are preserved across reseeds.
        for user in USER_SPECS:
            inserted_user = connection.execute(
                insert(User)
                .values(
                    id=user.id,
                    login=user.login,
                    display_name=user.display_name,
                    department=user.department,
                    active=user.active,
                    manager_id=user.manager_id,
                    password_hash=PASSWORDS.hash(secrets.token_bytes(32)),
                )
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(User.id)
            ).scalar_one_or_none()
            if inserted_user is not None:
                for role in user.roles:
                    connection.execute(
                        insert(UserRole)
                        .values(user_id=user.id, role=role)
                        .on_conflict_do_nothing()
                    )

        for item in EQUIPMENT_SPECS:
            connection.execute(
                insert(EquipmentItem)
                .values(id=item.id, normalized_name=item.normalized_name, active=item.active)
                .on_conflict_do_nothing(index_elements=["id"])
            )

        for asset in ASSET_SPECS:
            connection.execute(
                insert(Asset)
                .values(id=asset.id, asset_tag=asset.asset_tag, item_id=asset.item_id)
                .on_conflict_do_nothing(index_elements=["id"])
            )

        # Only initialize default department access rules for newly inserted application parents
        # so later rule revocations on existing applications are preserved across reseeds.
        for app in APPLICATION_SPECS:
            inserted_app = connection.execute(
                insert(Application)
                .values(
                    id=app.id,
                    name=app.name,
                    active=app.active,
                    owner_id=app.owner_id,
                )
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(Application.id)
            ).scalar_one_or_none()
            if inserted_app is not None:
                for dept in app.read_only_departments:
                    connection.execute(
                        insert(AccessRule)
                        .values(app_id=app.id, level="read_only", department=dept)
                        .on_conflict_do_nothing()
                    )
                for dept in app.edit_departments:
                    connection.execute(
                        insert(AccessRule)
                        .values(app_id=app.id, level="edit", department=dept)
                        .on_conflict_do_nothing()
                    )

        new_sw, new_eq, new_ac, skipped_existing, skipped_entitlements = (
            _validate_and_plan_new_tickets(connection)
        )

        inserted_tickets = 0
        for sw_spec in new_sw:
            _seed_software_ticket(connection, sw_spec)
            inserted_tickets += 1
        for eq_spec, approver_id in new_eq:
            if _seed_equipment_ticket(connection, eq_spec, approver_id=approver_id):
                inserted_tickets += 1
        for ac_spec, approver_id in new_ac:
            if _seed_access_ticket(connection, ac_spec, approver_id=approver_id):
                inserted_tickets += 1

    return SeedSummary(
        inserted_tickets=inserted_tickets,
        skipped_existing_tickets=skipped_existing,
        skipped_existing_entitlements=tuple(skipped_entitlements),
    )


if __name__ == "__main__":
    try:
        summary = seed_enterprise(InitSettings())
    except SeedCompatibilityError as error:
        raise SystemExit(f"Enterprise seed rejected: {error}") from None
    except Exception as error:  # noqa: BLE001 - never send driver details to task logs
        raise SystemExit(
            f"Enterprise seed failed ({type(error).__name__}). Check initialization and fixture conflicts."
        ) from None
    msg = (
        f"Synthetic enterprise dataset ready "
        f"(inserted={summary.inserted_tickets}, existing={summary.skipped_existing_tickets}"
    )
    if summary.skipped_existing_entitlements:
        msg += f", skipped_existing_entitlements={len(summary.skipped_existing_entitlements)}"
    print(msg + ").")
