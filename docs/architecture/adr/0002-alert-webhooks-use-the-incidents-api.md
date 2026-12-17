# ADR-0002: Alert webhooks create incidents through `POST incidents`

**Status**: Accepted
**Date**: 2026-12-09

## Context

Monitoring tools fire alerts when something breaks, and some alerts deserve an incident. Today a person reads the alert and declares the incident by hand, in Slack. We want a Datadog monitor to declare it directly, through a webhook.

A Datadog webhook is a static template: a URL, fixed headers and a JSON body in which Datadog replaces variables. It cannot sign a request, compute a value or map one value to another. It retries on a server error or a missed connection, not on a client error.

FireFighter already exposes a route that creates an incident for a machine, `POST /api/v2/firefighter/incidents`: a static bearer token, a flat JSON body, and a `dedup_key` that returns the open incident instead of creating a second one. The other routes do not fit: the Slack route only accepts requests signed by Slack, the web form needs a login session, and `POST raid/jira_bot` creates a Jira ticket, not an incident.

But an incident created through this route is poorer than one declared in Slack: it has no impacts and no Jira ticket, and it opens a Slack channel whatever its priority, where a Slack declaration opens one for P1–P3 only.

## Decision Drivers

- Deliver the feature: a Datadog alert creates an incident, with no manual step.
- An incident raised by an alert is handled like any other incident.
- Work with what a webhook can send: a static header and a templated JSON body.
- Never lose an alert, and never create two incidents for one.
- Add no new component and no new way to create an incident.

## Decision

### 1. Alerts use the existing route

A Datadog webhook creates incidents by calling `POST /api/v2/firefighter/incidents`. No route is added, and no service sits between Datadog and FireFighter.

### 2. The route creates a complete incident

One call creates what a Slack declaration creates: the incident, its impacts, a Jira ticket linked to it for every priority and, for P1–P3 only, a Slack channel. The route and the Slack declaration share these steps: neither has its own copy. This changes the route for every caller, not only for alerts. It has no callers today: on the deployment this was written for, no incident was ever created through it, and no API token in use is allowed to create incidents. Reading incidents on the same path, with `GET`, is used and keeps its behaviour; the category it returns gains two fields, its default flag and whether its incidents are escalated to the on-call.

Nobody assesses the impacts of an alert, so they are recorded as *N/A*.

### 3. On request, the route replaces bad data instead of rejecting it

By default the route rejects a value it cannot use, as it does today: a caller that makes a mistake is told so.

A webhook cannot read that answer. Datadog does not retry a client error: an alert rejected for its data would open no incident, and nobody would know. So a caller can ask, in its request, for the other behaviour, and the Datadog webhook does. When a value is then missing or cannot be used, the route replaces it with a default, says so in the incident and in its answer, and creates the incident. Even then it rejects what it cannot repair, such as a bad token or an unreadable body, and those rejections are monitored.

### 4. One open incident per monitor

The `dedup_key` identifies the monitor. Retries, re-notifications and a flapping monitor return the open incident; once it is past *Mitigated*, in post-mortem or closed, the next alert opens a new one. A multi-alert monitor calls the webhook once for each group that fires: the first call opens the incident, and a call for another group while it is open creates nothing.

### 5. Monitors opt in, and carry their own routing

Not every monitor creates incidents: a monitor opts in explicitly, and only its trigger calls the webhook, not its recovery. For now only P1 to P3 monitors opt in. How a monitor opts in is a matter of Datadog setup and not of this decision: a mention of the webhook in its message, or a tag matched by a notification rule. The setup guide describes both.

There is a single webhook. The priority, the category and the environment of the incident are not written in it: each monitor carries them, and the webhook reads them from the alert.

### 6. Responders take ownership

The creator of the incident is always the user of the token, a service user, and not a person. The route no longer takes a creator from the caller: a token would otherwise let its holder declare incidents in the name of anyone, and add users to FireFighter. A creator flagged as a bot, as a service user is, is not given the Commander role: the role is left empty, and not given to the service user, which could not act on anything addressed to it. FireFighter asks the responders invited to the incident channel to take the role and to complete what the alert could not provide. It reminds them, then, for a P1 or a P2, escalates: a message in the channel and, when an on-call service is configured, a notification of that on-call. A category whose team has no on-call can opt out of that notification: its incidents are escalated with the message alone. A P3 is never escalated, since nobody is paged for an incident that can wait: it is reminded instead, at a slower pace and during office hours, for as long as it has no Commander.

### Not decided here

- **One declaration service** shared by the Slack modal, the API and the web form. It would remove the remaining duplication, but the feature does not need it.
- **The web form**, which keeps its current result.
- **Closing the incident when the alert recovers.**
- **Changing the impacts after the declaration**, which no modal allows today.
- **Adding later groups of a multi-alert monitor to its open incident.**
- **Reporting the incident back to Datadog.**
- **Naming the on-call as Commander outside working hours.** It needs a definition of working hours, and an on-call per category.
- **An on-call per category.** There is one on-call service for the whole escalation: a category can only opt out of it, not name its own.

## Considered Options

- **Use `POST incidents` as it is**: configuration only, but alert incidents would have no impacts and no Jira ticket, and a P4 or P5 would open a Slack channel.
- **Extract one declaration service first**, then align the route: the cleanest code, but a refactor of every entry point before the feature can ship.
- **A dedicated route for alerts**: would protect existing callers of `POST incidents`, but the route has none, and it adds another way to create an incident.
- **A receiver service** between Datadog and FireFighter: allows any mapping, but it is a component to build, deploy and operate.
- **Reject what breaks the rules of the declaration form**: consistent with a declaration by a person, but a person sees the error and corrects it, while a rejected alert is lost.
- **Replace bad data for every caller**: one behaviour for the route, but a caller that can read an error would get a silently changed value for a typo.
- **Replace bad data for some tokens only**: no field in the request, but it adds configuration to the token, and what a call does no longer shows in the call.
- **One open incident per monitor and group**: unrelated causes get their own incident, but a monitor grouped by host whose forty hosts fail from one cause opens forty incidents.
- **One webhook per combination of priority, category and environment**: no change to the route, but the webhooks multiply and each holds ids to keep in line with FireFighter.

## Consequences

### Positive

- An incident raised by an alert is complete: impacts, a Jira ticket, and a Slack channel when its priority calls for one.
- One route creates incidents for every machine, and what it creates does not depend on whether a person or a machine declared the incident.
- An alert with imperfect data still opens an incident, flagged as such, instead of being dropped.
- Duplicate protection already exists and is enforced by the database.
- The webhook is answered before Slack and Jira are called, so a slow Slack or Jira does not cause a retry.

### Negative

- The route changes behaviour: a Jira ticket for every incident, no channel for P4–P5, replaced values when the caller asks for them, and a creator that the caller no longer chooses.
- A replaced value can put an incident in the wrong category, environment or priority: the wrong team is invited, or the incident is opened at a priority its monitor did not ask for.
- The impacts of an incident raised by an alert are never assessed: reports on impacts count these incidents as having none.
- No person commands the incident until a responder takes the role. The reminders and the escalation bound how long that lasts; they do not remove it, and without an on-call service configured nobody is paged. A P3 has the reminders only, during office hours: one that fires in the evening or at the weekend is called for once, then not again until the office opens.
- A multi-alert monitor firing for a second group leaves no trace in its open incident. When several groups fire together, the one whose call arrives first gives the incident its title.
- Datadog does not know that an incident was created: a webhook is one-way.
- The Slack modal and the API share steps but not yet one code path, and the web form still differs.

### Risks

- A noisy monitor that opts in opens real incidents and invites people. The opt-in and the limit to P1–P3 are the only guards, and the limit is a convention that nothing enforces.
- The request for replacement is a field of the webhook: if it is left out, alerts with imperfect data are rejected. The monitoring of rejections is what reveals it.
- The Slack channel and the Jira ticket are created after the answer, by a background task: if one fails, the incident exists and the webhook already got its answer. The task tries again, and a later alert of the same monitor completes an incident left without them; a failure that lasts needs monitoring.
- The route has to be reachable from the internet. Two guards protect it: the token, and a restriction of the route to the source addresses that Datadog publishes for its webhooks, enforced in front of FireFighter. A leaked token alone is then not enough, and what it allows is limited to creating incidents in the name of the service user, until it is revoked. The published addresses can change: the restriction has to be checked against them, or Datadog's calls are refused.
- The design relies on Datadog behaviour. Most of it was observed with real monitors calling a test webhook; one part was not: opting a monitor in by a tag alone, through a notification rule. The decision does not depend on it, since the mention in the monitor message was observed to work. What was observed is recorded in the implementation notes.

## Related documents

- [Incidents from Datadog alerts](../../usage/datadog-alerts.md): how to set up Datadog and a monitor.
- [Implementation notes](../alert-incidents-implementation.md): what was built, and what was observed and settled before this decision was accepted.
