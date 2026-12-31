---
slug: calendar-app-display-and-sync
version: 1
title: Calendar App Display and Sync Troubleshooting
audience: employees
category: software
active: true
effective_date: 2026-01-15
owner: IT Operations
---

# Calendar App Display and Sync Troubleshooting

## Scope

Use this guide when the Enterprise Calendar App displays a blank page, omits shared team calendars, or shows meeting invitations in the wrong time zone.

## Fixing Blank Pages and Stale Views

If the Calendar web view loads a blank screen or fails to render scheduled events:

1. Perform a hard reload of the Calendar tab and confirm that third-party script blockers are disabled for internal corporate domains.
2. Clear cached site data for the Calendar domain only, then sign back in through SSO.
3. Test in a private browser window to isolate conflicting browser extensions.

## Correcting Time Zone Mismatches and Missing Shared Calendars

1. Open **Calendar Settings > Regional Format** and confirm your primary time zone matches your workstation operating system time zone.
2. Under **Shared Calendars**, toggle the affected team calendar off and back on to trigger a fresh subscription sync.
3. Confirm with the calendar owner that view permissions are still granted to your department or account.

## When to Escalate to IT Support

Escalate to IT Support if the Calendar App remains blank in a private window with extensions disabled, if recurring invitations fail to send, or if shared room calendars return server errors.
