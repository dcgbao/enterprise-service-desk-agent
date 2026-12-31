---
slug: code-repository-git-authentication
version: 1
title: Code Repository Git Authentication Troubleshooting
audience: employees
category: software
active: true
effective_date: 2026-01-18
owner: Engineering Operations
---

# Code Repository Git Authentication Troubleshooting

## Scope

This guide covers `Permission denied (publickey)`, HTTP 401/403 clone failures, and expired personal access tokens when accessing the internal Code Repository over Git.

## Verifying Active Access Before Troubleshooting

Before resetting local Git credentials, confirm that you already hold the required `read_only` (clone/pull) or `edit` (push/merge) access level for **Code Repository**. If you only hold `read_only` access, push operations return HTTP 403 by policy; submit an application access request for `edit` access instead of opening a software incident.

## Fixing Expired Tokens and SSH Key Mismatches

1. Check whether your personal access token has expired and rotate it in your Code Repository user settings.
2. Clear stale credentials from your workstation credential helper (`git credential-osxkeychain` on macOS or Windows Credential Manager) and re-authenticate on the next fetch.
3. For SSH access, run `ssh -T` against the internal repository host to verify that your active agent key matches the public key registered in your profile.
4. Confirm you are connected to the corporate network or Enterprise VPN before retrying.

## When to Escalate to IT Support

Escalate to IT Support if `ssh -T` times out while VPN is connected, if valid credentials still return HTTP 500 errors, or if credential helper settings are blocked by workstation policy.
