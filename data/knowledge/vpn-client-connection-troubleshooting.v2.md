---
slug: vpn-client-connection-troubleshooting
version: 2
title: VPN Client Connection Troubleshooting
audience: employees
category: software
active: true
effective_date: 2026-01-20
owner: IT Operations
---

# VPN Client Connection Troubleshooting

## Scope and Supported Environments

This guide applies to the Enterprise VPN Client on managed macOS and Windows workstations. Ensure your base internet connection works outside the tunnel before diagnosing VPN errors.

## Fixing Handshake Timeouts and MFA Prompt Loops

If the Enterprise VPN Client times out during TLS handshake or repeats the multi-factor authentication (MFA) prompt:

1. Disconnect the tunnel and fully exit the Enterprise VPN Client.
2. Confirm your workstation clock is set to automatic network time; clock drift over 30 seconds invalidates MFA tokens.
3. Reopen the client, select the **Primary Corporate Gateway** profile, and complete one fresh SSO and MFA sign-in.
4. Wait 15 seconds for the tunnel status to display **Connected**.

## Resolving Internal DNS Failures Over VPN

If the VPN shows **Connected** but internal applications such as Code Repository or Analytics BI do not resolve:

1. Open **VPN Preferences > Connection** and verify that **Corporate Split-Tunnel DNS** is enabled.
2. Toggle the tunnel off and back on once to refresh local DNS resolvers.
3. Disable any personal browser VPN or private relay extensions that conflict with corporate DNS routing.

## When to Escalate to IT Support

Escalate to IT Support if the client reports an expired workstation device certificate, if connection attempts fail on multiple networks, or if internal DNS remains unreachable after toggling Split-Tunnel DNS. Provide your operating system, network type, exact error text, and the steps already tried.
