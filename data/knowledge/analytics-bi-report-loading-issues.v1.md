---
slug: analytics-bi-report-loading-issues
version: 1
title: Analytics BI Report Loading and Filter Troubleshooting
audience: employees
category: software
active: true
effective_date: 2026-01-18
owner: Finance Systems
---

# Analytics BI Report Loading and Filter Troubleshooting

## Scope

This guide covers stalled dashboard loads, query timeout messages, and missing edit buttons in **Analytics BI**.

## Resolving Dashboard Timeouts and Stale Filters

1. Reset saved dashboard filters to their default date range (30 days or less) before re-running the report.
2. Reload the page with browser cache bypassed and disable ad-blocking or script-blocking extensions on the Analytics BI domain.
3. Confirm your corporate VPN connection is active when accessing Analytics BI remotely.

## Distinguishing Software Errors from Access Levels

If dashboards load normally for viewing but the **Edit Report** or **Publish** controls are disabled, verify your granted access level:

- `read_only` access allows viewing dashboards and exporting permitted reports.
- `edit` access is restricted by department policy to **Engineering** and **Finance** users and requires Application Owner approval.

Do not open a software incident for missing edit permissions; submit an application access request instead if your department is eligible.

## When to Escalate to IT Support

Escalate to IT Support if default 30-day dashboards time out across multiple browsers, if charts display data-connector HTTP 502/504 errors, or if multiple team members are blocked from loading scheduled reports.
