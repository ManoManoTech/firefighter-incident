# Incidents from Datadog alerts

!!! warning "Proposed, not available yet"
    This page describes the setup decided in [ADR-0002](../architecture/adr/0002-alert-webhooks-use-the-incidents-api.md), which is still a proposal. The route does not behave this way yet: see the [implementation notes](../architecture/alert-incidents-implementation.md).

A Datadog monitor can open a FireFighter incident when it alerts. Datadog calls FireFighter through one webhook; each monitor says, with its tags and its priority, whether it opens incidents and where they go.

## What an alert creates

| Created | When |
|---|---|
| An incident, with a service user as creator and no Commander | Always |
| Impacts, all *N/A* | Always |
| A Jira ticket, linked to the incident | Always |
| A Slack channel, with the responders linked to the category invited | P1–P3 only |

While the incident of a monitor is open, further alerts of that monitor create nothing. Once it is closed, the next alert opens a new incident. FireFighter does not close the incident when the alert recovers: the responders do.

## Set up FireFighter, once

1. Create a user for the integration, with the `incidents.add_incident` permission and nothing else.
2. Create an API token for that user, and store it as a secret.
3. Make `POST /api/v2/firefighter/incidents` reachable by Datadog, which calls from the internet. Publish that exact path and method only, and keep the rest of the API private.
4. Restrict that route to the addresses Datadog calls from. Datadog publishes them in the `webhooks` section of `https://ip-ranges.<datadog site>`, for example `https://ip-ranges.datadoghq.eu`. This is done in the gateway or load balancer in front of FireFighter, not in FireFighter.
5. Check the restriction against that list on a schedule, and alert when they differ. The list changes rarely, but a stale restriction refuses Datadog's calls, and no incident is opened.

## Set up Datadog, once

### The webhook

In *Integrations > Webhooks*, create one webhook:

- **URL**: `https://<firefighter host>/api/v2/firefighter/incidents`
- **Custom headers**:

    ```json
    {"Authorization": "Bearer <token>", "Content-Type": "application/json"}
    ```

- **Payload**:

    ```json
    {
      "title": "$EVENT_TITLE",
      "description": "A Datadog monitor is alerting and opened this incident automatically. Nobody has looked at it yet: please take ownership and investigate.\n\nWhat fired: $ALERT_STATUS\nWhere: $ALERT_SCOPE\n\nAlert: $LINK\nMonitor: https://<datadog site>/monitors/$ALERT_ID",
      "priority": "$ALERT_PRIORITY",
      "incident_category_id": "$TAGS[incident_category]",
      "environment": "$TAGS[env]",
      "dedup_key": "datadog-monitor-$ALERT_ID",
      "on_invalid": "replace"
    }
    ```

Do not leave `on_invalid` out. Without it FireFighter rejects an alert whose priority, category or environment it cannot use, Datadog does not retry, and no incident is opened. With it, FireFighter replaces the value by its default and says so in the incident.

The description is a text of the webhook, not the message of the alert: an alert message is written for a notification, can be long, and carries mentions that mean nothing in an incident. It says that a monitor opened the incident, gives what fired and where, and links to the alert (with its full message) and to the monitor.

The *What fired* and *Where* lines can be blank: Datadog does not fill the first for every type of monitor, a logs monitor for example, nor the second for a monitor that is not grouped. The title and the two links always say which monitor alerted.

Two recommendations:

- **Keep the token out of the header.** Store it as a webhook custom variable marked *hide from view*, for example `FIREFIGHTER_TOKEN`, and write the header as `"Bearer $FIREFIGHTER_TOKEN"`. Nobody can then read it in the settings of the webhook, and rotating it is one change. Custom variables belong to the whole Datadog organisation, not to one webhook: anyone allowed to manage webhooks can use the variable in a webhook of their own, so keep that right to the team that owns this one.
- **Define the webhook as code**, with the Datadog provider of your infrastructure tool, if you manage Datadog that way. The payload decides the priority, the category and the environment of every incident: a change to it is then reviewed and has a history, and the webhook can be rebuilt. The token has to be a hidden variable in that case, since it cannot sit in a repository.

### The notification rule

In *Monitors > Settings > Notification rules*, create one rule:

- **Scope**: `impact:true`
- **Recipient**: the webhook, as a conditional recipient notified on *Alert* only.

With this rule no monitor message has to mention the webhook, and a warning, a recovery or a missing-data notification does not call it.

### A monitor on rejected calls

Datadog does not retry a call that FireFighter rejects. Create a monitor on the 4xx answers of the route, so that a rejected alert is seen instead of lost.

## Opt a monitor in

The tag names used on this page, `impact` and `incident_category`, are examples. FireFighter never sees them: they only appear in the notification rule and in the payload of the webhook, so choose the names that suit your Datadog organisation and use them in both places.

Set this on the monitor. Its message does not change.

| On the monitor | Role | If missing |
|---|---|---|
| Tag `impact:true` | Opt-in | The monitor creates no incident |
| Priority, P1 to P3 | Priority of the incident | The default priority of FireFighter |
| Tag `incident_category:<category id>` | Category of the incident: who is invited, and the category of the Jira ticket | The default category |

- **Always give the monitor a priority.** Without one, the incident gets the default priority of FireFighter, the one its declaration forms preselect, which may be higher than the alert deserves.
- **Only P1 to P3 monitors opt in**, for now. Nothing enforces it: a P4 or P5 monitor tagged `impact:true` creates an incident and a Jira ticket, without a Slack channel.
- **The category is an id**, to look up in FireFighter: a category name is not unique and does not survive as a Datadog tag. The tag key is `incident_category` and not `category`, a common key that monitors may already use for something else.
- **One monitor, one category.** A monitor that covers several services, through its query or a group by service, opens a single incident in the category of its tag, whichever service fired. When those services belong to different teams, use one monitor per team, each with its own `incident_category`.
- **The environment is not set on the monitor.** It comes from the `env` of the data the monitor watches, when its query is scoped to one environment or grouped by `env`. A value FireFighter does not know is replaced by the default environment, unless the settings of FireFighter declare it as an alias, such as `prod` for `PRD`.
- **Add an `env:<environment value>` tag only when the query has no `env`.** Without it the incident gets the default environment. Never tag a monitor with a value other than the one of its data: Datadog then sends the last of the two in alphabetical order, which may not be the one you meant.
- **Keep the name of the monitor short.** Datadog puts the priority, the transition and the group that fired in front of it in the title, as in `[P3] [Triggered on {env:prd}] name`, and FireFighter truncates a title at 128 characters.

The monitors that create incidents are found by filtering the monitor list on `impact:true`.

## When an incident opens

The incident has no Commander. FireFighter posts a message in the incident channel, asking one of the responders to take the role and to check the priority, the category, the title, the summary and the environment, which come from the monitor. When FireFighter had to replace a value, the summary says which one.

Until someone takes the role, FireFighter repeats the request in the channel every 15 minutes, for two hours. If nobody has, it notifies the on-call: after 30 minutes for a P1, after two hours for a P2 or a P3.

The impacts stay *N/A*: nothing changes them after the declaration.
