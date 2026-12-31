---
slug: email-client-authentication-and-sync
version: 1
title: Email Client Authentication and Sync Troubleshooting
audience: employees
category: software
active: true
effective_date: 2026-01-15
owner: IT Operations
---

# Email Client Authentication and Sync Troubleshooting

## Scope

This guide addresses sign-in loops, stalled inbox synchronization, and stuck outbox messages in the Enterprise Email Client on desktop and web browsers.

## Refreshing Expired OAuth Sessions

When the Enterprise Email Client repeatedly prompts for credentials or shows "Authentication Required":

1. Sign in to the web mail portal in a supported browser to confirm your corporate account is active and unlocked.
2. In the desktop Email Client, open **Account Settings > Authentication** and select **Refresh Sign-In Token**.
3. Complete the SSO prompt and restart the Email Client.

## Clearing Offline Mode and Stuck Outbox Items

If new messages stop arriving or outgoing emails remain in the Outbox:

1. Verify that **Work Offline** is unchecked in the main toolbar.
2. Inspect the Outbox for messages with attachments larger than 25 MB, which exceed the corporate mail gateway limit; move oversized attachments to shared workspace storage instead.
3. Run **Folder > Sync All Folders** and wait two minutes for header indexing to finish.

## When to Escalate to IT Support

Escalate to IT Support if the web portal also fails to load your mailbox, if your mailbox quota warning remains active after clearing deleted items, or if profile repair does not restore mail delivery.
