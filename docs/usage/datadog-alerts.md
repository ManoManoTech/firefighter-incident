# Incidents from Datadog alerts

!!! note "FireFighter 0.0.85 or later"
    This page describes the setup decided in [ADR-0002](../architecture/adr/0002-alert-webhooks-use-the-incidents-api.md), available from FireFighter 0.0.85. How the route works is in the [implementation notes](../architecture/alert-incidents-implementation.md).

A Datadog monitor can open a FireFighter incident when it alerts. Datadog calls FireFighter through one webhook; each monitor says whether it opens incidents and, with its tags and its priority, where they go.

## What an alert creates

| Created | When |
|---|---|
| An incident, with a service user as creator and no Commander | Always |
| Impacts, all *N/A* | Always |
| A Jira ticket, linked to the incident | Always |
| A Slack channel, with the responders linked to the category invited | P1–P3 only |

While the incident of a monitor is open, further alerts of that monitor create nothing. Once it is past *Mitigated*, in post-mortem or closed, the next alert opens a new incident. FireFighter does not close the incident when the alert recovers: the responders do.

## Set up FireFighter, once

1. Create a user for the integration, with the `incidents.add_incident` permission and nothing else, and tick its **bot** flag in the back-office. A bot holds no role: the incidents it declares have no Commander until a responder takes the role. Without the flag, the integration is made Commander of every incident it declares, and nobody is asked to take over.
2. Create an API token for that user, and store it as a secret.
3. Make `POST /api/v2/firefighter/incidents` reachable by Datadog, which calls from the internet. Publish that exact path and method only, and keep the rest of the API private.
4. Restrict that route to the addresses Datadog calls from. Datadog publishes them in the `webhooks` section of `https://ip-ranges.<datadog site>`, for example `https://ip-ranges.datadoghq.eu`. This is done in front of FireFighter, not in FireFighter, at the outermost layer that sees Datadog's address: a CDN or an edge proxy if there is one, otherwise the gateway or the load balancer. A layer behind a proxy sees the address of the proxy. Then send a test alert and check that the call arrives.
5. Check the restriction against that list on a schedule, and alert when they differ. The list changes rarely, but a stale restriction refuses Datadog's calls, and no incident is opened.
6. Set `FF_COMMANDER_CALL_ONCALL_SERVICE` to the id of the PagerDuty service whose on-call takes an incident nobody claimed, if you use the PagerDuty integration.
7. In the admin, turn off **Escalate to the on-call** on the categories whose team has no on-call. Their incidents are escalated in the channel only, and nobody is paged.
8. Flag one incident category as the default, in the admin. It receives the alerts whose category is missing or unknown, so choose a general one, whose responders can take an incident nobody owns yet. Without a default category, such an alert is rejected and opens no incident.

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

### Which alerts call the webhook

Only the trigger of a monitor that opted in must call the webhook: not a warning, a recovery or a missing-data notification. There are two ways to get this. Choose one for your organisation.

**A mention in the message of the monitor.** This is the way that was tested. Each monitor that opts in carries this line in its message:

```text
{{#is_alert}}@webhook-<name of the webhook>{{/is_alert}}
```

- The condition is what keeps recoveries from calling the webhook: a mention outside of it calls the webhook on every notification.
- A monitor that renotifies calls the webhook again each time. While its incident is open the call creates nothing, but once the incident is closed, the next renotification of a monitor still in alert opens a new one. To leave renotifications out, nest a second condition: `{{#is_alert}}{{^is_renotify}}@webhook-<name>{{/is_renotify}}{{/is_alert}}`. The nested form was not tested.

**A notification rule.** No monitor message is edited: a monitor opts in with a tag alone. In *Monitors > Settings > Notification rules*, create one rule:

- **Scope**: `impact:true`
- **Recipient**: the webhook, as a conditional recipient notified on *Alert* only.

This way was not tested. Datadog documents that a rule can notify any integration, but check on your organisation that it accepts a webhook, and whether a renotification calls it. Creating a rule needs a Datadog permission that monitor owners usually do not have.

### A monitor on rejected calls

Datadog does not retry a call that FireFighter rejects. Create a monitor on the 4xx answers of the route, so that a rejected alert is seen instead of lost.

## Opt a monitor in

The tag names used on this page, `impact` and `incident_category`, are examples. FireFighter never sees them: they only appear in Datadog, in the payload of the webhook and in the notification rule if you use one, so choose the names that suit your organisation and use them consistently.

Set this on the monitor.

| On the monitor | Role | If missing |
|---|---|---|
| The mention of the webhook in its message, or the tag `impact:true` with a notification rule | Opt-in | The monitor creates no incident |
| Priority, P1 to P3 | Priority of the incident | The default priority of FireFighter |
| Tag `incident_category:<category id>` | Category of the incident: who is invited, and the category of the Jira ticket | The default category |

- **Always give the monitor a priority.** Without one, the incident gets the default priority of FireFighter, the one its declaration forms preselect, which may be higher than the alert deserves.
- **Only P1 to P3 monitors opt in**, for now. Nothing enforces it: a P4 or P5 monitor that opts in creates an incident and a Jira ticket, without a Slack channel.
- **The category is an id**, to look up in FireFighter: a category name is not unique and does not survive as a Datadog tag. The tag key is `incident_category` and not `category`, a common key that monitors may already use for something else.
- **A team without on-call** gets a category of its own, with **Escalate to the on-call** turned off, and its monitors use that category. Its incidents then never page the on-call of the escalation: only the responders of the category are called.
- **One monitor, one category.** A monitor that covers several services, through its query or a group by service, opens a single incident in the category of its tag, whichever service fired. When those services belong to different teams, use one monitor per team, each with its own `incident_category`.
- **The environment is not set on the monitor.** It comes from the `env` of the data the monitor watches, when its query is scoped to one environment or grouped by `env`. A value FireFighter does not know is replaced by the default environment, unless FireFighter declares it as an alias with the `FF_API_ENVIRONMENT_ALIASES` setting, such as `prod:PRD`.
- **Add an `env:<environment value>` tag only when the query has no `env`.** Without it the incident gets the default environment. Never tag a monitor with a value other than the one of its data: Datadog then sends the last of the two in alphabetical order, which may not be the one you meant.
- **Keep the name of the monitor short.** Datadog puts the priority, the transition and the group that fired in front of it in the title, as in `[P3] [Triggered on {env:prd}] name`, and FireFighter truncates a title at 128 characters. Do not repeat the group in the name: a monitor grouped by service whose name also contains the service shows it twice. The full name is always one click away, through the monitor link of the description.

Tag every monitor that opts in with `impact:true`, even when the opt-in is the mention: the monitors that create incidents are then found by filtering the monitor list on that tag.

## When an incident opens

The incident has no Commander. FireFighter posts a message in the incident channel, asking one of the responders to take the role and to check the priority, the category, the title, the summary and the environment, which come from the monitor. When FireFighter had to replace a value, the summary says which one.

Until someone takes the role, FireFighter repeats the request in the channel: every 15 minutes for two hours for a P1 or a P2, at any hour, and every 30 minutes with no end for a P3, during office hours only. If nobody has, it escalates a P1 after 30 minutes and a P2 after two hours. A P3 is never escalated. The escalation is a message in the channel and, when the `FF_COMMANDER_CALL_ONCALL_SERVICE` setting names a PagerDuty service, a notification of its on-call. Set it: without it nobody is paged. An incident whose category has **Escalate to the on-call** turned off is escalated in the channel only: the on-call is never notified. The category is read at the escalation, so an incident moved to such a category before then is not paged. The delays are settings too (`FF_COMMANDER_CALL_*`).

A P3 raised to P1 or P2 while it has no Commander is called for again, and its delays start over from that new call.

The impacts stay *N/A*: nothing changes them after the declaration.
