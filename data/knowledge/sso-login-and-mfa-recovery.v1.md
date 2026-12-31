---
slug: sso-login-and-mfa-recovery
version: 1
title: Single Sign-On Login and MFA Recovery Guide
audience: employees
category: software
active: true
effective_date: 2026-01-15
owner: IT Security
---

# Single Sign-On Login and MFA Recovery Guide

## Scope

This guide helps employees diagnose corporate Single Sign-On (SSO) sign-in loops, rejected one-time MFA codes, and browser session cookie errors across internal web applications.

## Resolving Redirect Loops and Cookie Errors

1. Ensure the application URL matches the official internal bookmark without stale query tokens.
2. Confirm that cookies are enabled for the corporate SSO domain and that browser tracking protection does not block same-site session cookies.
3. Sign out of all open internal tabs, close the browser completely, and start a fresh sign-in session.

## Fixing Rejected MFA Verification Codes

1. Verify that your mobile authenticator device uses automatic network time synchronization.
2. Wait for the next 30-second code cycle and enter the new six-digit code once; reusing a previously submitted code is rejected by design.
3. If you recently replaced your mobile device, do not repeatedly submit invalid codes because five consecutive failures trigger a temporary sign-in throttle.

## When to Escalate to IT Support

Escalate to IT Support if your authenticator device was lost or replaced, if your account reports a deactivated or locked status, or if SSO fails across multiple internal applications after clearing cookies.
