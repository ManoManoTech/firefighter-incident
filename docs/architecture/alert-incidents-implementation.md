# Incidents from alerts: implementation notes

Working notes for [ADR-0002](adr/0002-alert-webhooks-use-the-incidents-api.md): what was built, and what was settled before the decision was accepted. They are meant to become tickets, and to be removed once the work is done. The setup seen from Datadog is in [Incidents from Datadog alerts](../usage/datadog-alerts.md).

## Status of the work

Everything under *What to build* is implemented. It was written as five pull requests stacked in this order, then merged at once, with the fixes of the final review, through #450, which replaced them.

| Step | Pull request |
|---|---|
| Extract the Jira step from the Slack declaration form (no behaviour change) | #433 |
| Jira reporter for a user without a Jira account | #434 |
| Default flag on the incident category | #435 |
| The route: complete incident, accepted fields, replacement on request | #436 |
| No Commander at the declaration, the call for one, reminders and escalation, the category option to skip the on-call | #437 |

Where the code lives: `firefighter/api/incident_declaration.py` (preparing the body, the impacts, the steps after the answer), `firefighter/api/tasks.py` (the task that runs those steps), `firefighter/raid/incident_ticket.py` (the Jira step), `firefighter/slack/tasks/call_for_commander.py` (reminders and escalation).

## Settled before the ADR was accepted

- [x] **Monitor tags in the webhook.** Confirmed with a test monitor: `$TAGS[incident_category]` gives the value of the monitor's tag, and `$ALERT_PRIORITY` gives the priority as `P3`.
- [x] **Two values for one tag key.** Observed: the webhook sends one value, the last in alphabetical order. A monitor tagged `env:prd` on data in `env:stg` sends `stg` in `$TAGS[env]`; tagged `env:zzz` on the same data, it sends `zzz`. Neither the monitor nor the data wins as such. Consequence: an alert must carry a single `env` value, so the setup guide asks for no `env` tag on a monitor whose data already carries one. In every test call the monitor was tagged too: a call where the `env` of the data is the only value was not observed, though the data's value was in `$TAGS` each time.
- [x] **How a monitor opts in.** Confirmed: a mention of the webhook inside the alert condition of the monitor message calls it on the trigger and not on the recovery. Not tested: a webhook as the conditional recipient of a notification rule. The API takes recipients in the format of a monitor mention, with a condition on the transition (`transition_type:is_alert`), and Datadog documents that a rule can notify any integration, but creating a rule needs a permission (`monitor_config_policy_write` or `monitor_notification_rules_write`) that was not available. Decided: the ADR does not depend on the mechanism. The setup guide gives both, and the rule is to be checked by whoever sets it up, including whether a renotification calls the webhook.
- [x] **`$ALERT_STATUS` and `$ALERT_SCOPE`.** Observed on a metric monitor and a logs monitor. `$ALERT_STATUS` is a full sentence with the metric, its scope and the threshold for a metric monitor, and is empty for a logs monitor. `$ALERT_SCOPE` is empty for a simple alert and gives the group (`env:stg`) for a multi alert. So either line of the description can be blank, and both are for a logs monitor that is a simple alert. Decided: blank lines are accepted. The description is stored as the webhook sends it, and the title and the two links are always there. Other types of monitor were not observed.
- [x] **One call per group.** Observed: a multi-alert monitor whose two groups trigger together calls the webhook twice, a fraction of a second apart. The `dedup_key` makes the second call return the incident of the first, and which group gives the incident its title is a matter of arrival order. A group can also have an empty value, which gives a title such as `[Triggered on {env:}] name`.
- [x] **Restricting the route by source address.** The route is to be limited to the addresses Datadog publishes for its webhooks (six IPv4 ranges for the EU site when this was written). The restriction belongs to the outermost layer that sees Datadog's address: a CDN or an edge proxy when there is one, otherwise the gateway. Behind such a proxy a gateway sees the address of the proxy, and may offer no restriction by address at all. On the deployment this was written for, that layer is a CDN in front of the public gateway, and it is feasible there: its configuration already restricts a single path of the same public host to a list of addresses, and already builds a list from the ranges Datadog publishes. What remains is the change itself, by the owners of that configuration. A scheduled check compares the restriction with the published list and alerts on a difference; it does not change the gateway by itself.
- [x] **The default category.** FireFighter has a default environment and a default priority (a `default` flag on each), but no default category. Decided: the category gets the same `default` flag, set in the admin on an existing category, with at most one category carrying it. The declaration forms do not preselect it: a preselected category invites people to leave it wrong. A deployment that flags no category has no default, and a missing or unusable category is then rejected, in both modes. The category to flag is the one whose responders can take an incident nobody owns yet, typically a general one, and not the category of a specialised team.
- [x] **The title prefix.** Observed: `$EVENT_TITLE` is `[P3] [Triggered on {group}] name of the monitor`, the priority coming first when the monitor has one, and `[P3] [Triggered] name` for a simple alert. With a long group it passes 128 characters and the truncation cuts the name. Decided: the truncation is accepted. Datadog has no webhook variable for the name of the monitor alone, the prefix is the only place where the group that fired appears, and the description links to the monitor, which shows the full name. The route does not strip the prefix: it would have to recognise the format of one caller, and names of monitors often start with a bracket themselves. The setup guide tells how to keep titles short.

### Observed on existing monitors

Read from existing monitors and the alert events they produced, before the test with a webhook. An event shows what Datadog holds, not what a webhook sends: the test above gave the rest.

- **Monitor tags reach the alert event**, on triggers and on recoveries, for the log monitors observed.
- **A key carried by both the monitor and the group gives two values.** A monitor tagged `service:a` and grouped by service produces events with `service:a` and `service:b`. The test confirmed the same for `env`.
- **`category` is already used as a tag key** by monitors, for another purpose. The category tag is therefore `incident_category`. No alert event carries an `impact` tag.
- **Tag values are rewritten on the event**: a value starting with `@` arrives with `_` instead. A category id, a UUID, is not affected.
- **Titles pass 128 characters in practice**: a monitor grouped by service, with the service repeated in its name, gives a title of about 140 characters.

## What to build

### 1. The route creates a complete incident

| Rule | Today | Target |
|---|---|---|
| Impacts | None | Every impact *N/A*; the business impact of the Jira ticket is then left empty |
| Platform | Not set | All |
| Slack channel | Every priority | P1–P3 only |
| Jira ticket | No | Yes, for every priority, linked to the incident |
| `dedup_key` | An open match returns 200 | Unchanged, and checked before anything else: a match creates no impacts, channel or ticket |

The route still answers 201 as soon as the incident and its impacts are saved. The Slack channel and the Jira ticket are created after the answer, by a Celery task, `api.open_incident_channel_and_ticket`, queued once the incident is committed. No web worker waits for Slack or Jira, so a burst of alerts does not hold them all.

The task can run any number of times for one incident: it skips the channel when the incident has one, and the ticket when it has one, and two runs at the same time are reduced to one. For an incident that gets a channel (P1–P3), the ticket waits for the channel, so that the Jira step can link them (bookmark, link in the announcement, remote link in Jira): while the channel is missing, the run logs a warning, leaves the ticket for the next run, and the task runs again. On its last run the task creates the ticket even without the channel: a ticket without the link is better than no ticket. If a step fails, it is logged at error level, and the task runs again after a minute, three times at most. A later call with the same `dedup_key` still answers 200 and creates no incident, but queues the task again when it finds the incident without its channel or its ticket: a retry or a re-notification of the monitor repairs what a stopped worker or an outage left undone.

Running the Jira step again links the issue an earlier attempt created instead of creating a second one, short of the limits below. Each attempt is recorded in the cache, with the key of the issue as soon as Jira gives it, and the issue carries the label `firefighter-incident-<id>`: an issue created by an attempt that failed afterwards (reading it back, saving the ticket) is linked by the next attempt, found by its key or, if the cache forgot it, by its label. After an attempt whose outcome is unknown (the connection broke during the request, or Jira answered with an error 5xx), no issue is created for 150 seconds, the time assumed for Jira's search to show it; on the last run this is logged at error level, with the label to look for. The Slack declaration form runs the step once and is unchanged.

The incident stores its environment and the platform `platform-All` in `custom_fields`, in the shape the Slack declaration form uses, so that its post-mortem ticket gets them as well.

The steps of the Slack declaration are reused:

| Step | Today | For the route |
|---|---|---|
| Impacts | `SelectImpactForm(impacts).save(incident=...)`, callable from anywhere | Called as it is |
| Slack channel | The `create_incident_conversation` signal, which the route already sends | Sent for P1–P3 only (`priority.value <= 3`, the test the Jira step already uses) |
| Jira ticket | `UnifiedIncidentForm._create_jira_ticket`, a private method of the Slack declaration form | Extracted |

`_create_jira_ticket` takes the incident, the creator and the impacts as arguments; the only thing it reads from the form is `self._jira_extra_fields`. So:

1. Move its body, unchanged, to a function in the `raid` app: `create_jira_ticket_for_incident(incident, creator, impacts_data, jira_extra_fields)`.
2. `UnifiedIncidentForm` calls that function with its `_jira_extra_fields`. A Slack declaration behaves as before, and the existing tests of the form cover the move.
3. The route calls the same function after its answer, once the channel step is done, with the default platform and the incident's environment as extra fields. Only when `ENABLE_RAID` is set.

The order matters, and is the order of the Slack declaration: the channel first, then the Jira step. The announcement of the incident is posted and pinned when the channel is created, before any ticket exists, so without a Jira link. The Jira step then sends the same announcement again, which updates it in place, and the link appears. A ticket created before the channel would give the link at once, but two orders for one workflow.

The Jira step does more than create the ticket, and the move carries all of it to the route:

- it saves the impacts on the ticket, and sets the watchers of the ticket;
- it links the ticket to the incident page and, when there is one, to the Slack channel;
- for P1–P3, it adds a bookmark of the ticket to the channel and refreshes the announcement;
- for P4–P5, it sends a direct message to the reporter of the ticket and an alert to the channel of Jira alerts.

Two things follow:

- The function lives in the `raid` app and posts to Slack. The dependency exists today inside the form, and the move only makes it visible: it is accepted for this step, which changes no behaviour.
- For a P4 or a P5 created by a service user, the direct message goes to the reporter of the ticket, the default reporter, and not to a person concerned by the incident. Only P1 to P3 monitors opt in for now; to cover with a test.

The announcement posted in the general incidents channel is sent once, before the ticket, and never updated: it carries no Jira link, for a Slack declaration as for the route.

### 2. What the route accepts

- `created_by_email` is ignored. The creator is always the user of the bearer token. Today the field is required, and `CreatableSlugRelatedField` creates a user for an email it does not know: with it, a token lets its holder name anyone as the creator and add users.
- `priority`: the priority value, as `P2` or `2`. An alternative to `priority_id`.
- `environment`: the environment value, matched without regard to case, or an alias of it. An alternative to `environment_id`.
- `incident_category_id`: unchanged.
- `ignore` is read-only: a caller cannot declare an incident left out of the statistics. The field is still returned.

### 3. Replace instead of reject, on request

The request takes a new field, `on_invalid`, with two values:

- `reject`, the default: a value the route cannot use gets a 4xx answer that names it, as today.
- `replace`: the table below applies. The Datadog webhook sends this value.

The mode shows in the call, and needs no configuration on the token. The answer of the route lists the fields that were replaced, in a `replaced` field, for a caller that reads it.

| Value | Problem | The route, with `on_invalid: replace` |
|---|---|---|
| Title | Longer than 128 characters | Truncates it |
| Title | Shorter than the 10 characters the declaration form asks for | Accepts it |
| Description | Longer than 1200 characters | Truncates it |
| Description | Missing or empty | Replaces it: the line saying what was replaced is then all there is |
| `dedup_key` | Longer than 160 characters | Truncates it, then strips the spaces at its end, when looking the incident up as when storing it. Two keys that share their first 160 characters are then one key: keep the part that identifies the monitor at the start |
| `dedup_key` | Empty, or only spaces | Drops it: the incident is declared without a key, so a retry creates another one |
| `priority_id` or `environment_id` | Unknown, with a valid `priority` or `environment` beside it | Uses the valid value, and reports the id as replaced (`priority_id`, `environment_id`) |
| Priority | Missing, empty, unknown or closed to new incidents | Uses the default priority, the one flagged `default` |
| Environment | Missing or empty | Uses the default environment |
| Environment | Unknown, such as a mistyped tag or the empty value of a group | Uses the default environment |
| Category | Missing, unknown or disabled for creation | Uses the default category, the one flagged `default`; rejects the call when none is flagged |

An empty value counts as missing. A webhook always sends every field of its payload: `$TAGS[key]` is empty when the alert has no such tag, and `$ALERT_PRIORITY` is expected to be empty for a monitor without a priority, which was not observed.

The three values that route the incident follow one rule: a priority, an environment or a category that is missing, empty or unknown is replaced by the default of its kind, and does not reject the call. The one exception is a deployment with no default category: there is then nothing to replace a category with. The default priority and the default environment are the ones the declaration forms preselect. A deployment whose default priority is high should know that an alert without a priority opens an incident at that priority, with what it brings: a Slack channel, invited responders and, where the priority asks for one, a post-mortem.

The environment aliases are a setting, `FF_API_ENVIRONMENT_ALIASES`, a mapping of alias to environment value such as `prod:PRD`, empty by default: which names a deployment uses for its environments outside FireFighter is its own business, and nothing is built in. An alias is read in both modes: it is a name the deployment declared, not a value to repair, and it is not reported as replaced. Without an alias, a value such as `prod` is unknown: rejected by default, and given the default environment with `on_invalid: replace`. A pair that cannot be read is left out with a warning in the logs and does not stop the application; an alias of an environment that does not exist is reported, at warning level, when a call uses it.

When a value was replaced, a line added at the end of the description says which one.

A priority closed to new incidents counts as unknown, given by value or by `priority_id`, as does a value of more than nine digits. A default priority closed to new incidents counts as none: the call is then rejected.

Slack sequences that notify people in the title and the description (`<!channel>`, `<!here>`, `<!subteam^…>`, `<@U…>`, `<#C…>`) lose their angle brackets, in both modes, so that a caller cannot notify anyone. Nothing else is escaped, and this is not reported in `replaced`.

The `dedup_key` is read as it is stored, as text and without the spaces around it, in both modes.

Rejected in both modes: a missing or invalid token, a body that is not valid JSON, an empty title, and an `on_invalid` that is neither of its two values. An empty `dedup_key` is rejected in the default mode only. Also rejected with `on_invalid: replace`, for lack of anything to replace with: a category that cannot be used when no default category is flagged, or when the flagged one is closed to new incidents (which the admin refuses), and a priority or an environment that cannot be used on a deployment that flags no default one, which the declaration forms need too. In the default mode, a category closed to new incidents is rejected, as in the declaration forms. A call rejected for its data is logged at warning level with its `dedup_key`; a call rejected for its token is not, since the body is not read.

### 4. Jira reporter for a user without a Jira account

The reporter of the Jira ticket is the creator's Jira account. A service user has none: the lookup raises `JiraUserNotFoundError`, which `raid.service.get_jira_user_from_user` does not catch (it falls back to the default reporter only on `JiraAPIError`), so the ticket would never be created. Fall back to the default reporter, `RAID_DEFAULT_JIRA_QRAFT_USER_ID`, in that case too.

### 5. The ownership message

`Incident.objects.declare()` gives every required role to the creator. When the creator is flagged as a bot (`User.bot`), the roles are left unassigned instead, all of them and not only Commander: a service user as Commander is worse than no Commander. The test is the flag, not the token and not the Slack account: a person who declares through the route is made Commander, whether or not FireFighter has linked them to Slack yet, and a service user whose email Slack happens to know stays without roles. A bot is not looked up in Slack when the channel opens.

| Feature | With a service user as Commander | With no Commander |
|---|---|---|
| Opening message and closure reminders in the channel | Address the service user by name, to nobody | Already say that no Commander is assigned and that someone has to take the role |
| Switch to the Jira-ticket workflow | Reserved to the Commander, so nobody can | Open to anyone |
| Assignee of the post-mortem ticket | Looks for the service user in Jira, fails and logs it | Skipped |
| *Role assigned to you* direct message | Reads the Slack account of the service user | Not sent |

`incident_created_roles_dm` read `role.user.slack_user`, which raised for a user without a Slack account instead of returning nothing: fixed with the route.

Then post a message in the incident channel, addressed to the responders invited through the category. It asks one of them to take the Commander role, with a button that opens the *Update roles* modal, the existing way to take a role, and lists what to check:

| Data | Value on an alert incident | Completed with |
|---|---|---|
| Commander, and any other required role | Unassigned | The button, which opens the *Update roles* modal |
| Priority and category | From the monitor, or replaced | The *Update status* modal |
| Title and summary | The alert title and the text of the webhook | The *Edit* modal |
| Environment | From the monitor, or the default | The *Edit* modal |

While the role is unassigned:

- **Reminders.** For a P1 or a P2, the request is repeated in the channel every 15 minutes, for two hours. For a P3, which is never escalated, it is repeated every 30 minutes with no end (`FF_COMMANDER_CALL_UNESCALATED_REMINDER_INTERVAL_MINUTES`): nothing else would ask for its Commander. The reminders of a P3 are made during office hours only, Monday to Friday from 9:00 to 17:59 in the time zone of the server, with no notion of public holidays; those of a P1 or a P2 at any hour. The first call is made when the channel opens, whatever the hour. It stops as soon as someone takes the role, when the incident is mitigated or closed, or when it is lowered to P4 or P5.
- **Escalation.** If nobody has taken the role, a P1 or a P2 is escalated, once: after 30 minutes for a P1, after two hours for a P2. A P3 is never escalated: it can wait, and nobody is paged for it. The line is a setting, `FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY`, 2 by default. A message in the channel says so and mentions the responders again, and the on-call of a PagerDuty service is notified, through the PagerDuty integration. That service is a setting, `FF_COMMANDER_CALL_ONCALL_SERVICE`, empty by default: without it, or without the PagerDuty integration, the escalation is the message alone. The delays are settings too (`FF_COMMANDER_CALL_*`).
- **A category without on-call.** An incident category has an option, `escalate_to_oncall`, on by default and set in the admin. Turned off, the on-call is not notified for the incidents of that category: the escalation is the message in the channel alone, which still mentions the responders. It is meant for a category whose team has no on-call. The category is read when the incident is escalated, not when it was called for: an incident moved to such a category in the meantime is not paged.
- **After the escalation**, the reminders go on until their two hours are over: a P1 escalated after 30 minutes is still reminded, since nobody has taken the role yet.
- **How it runs.** A periodic task, `slack.call_for_commander`, checks every five minutes, at any hour. A reminder does not mention the responders again: only the first call and the escalation do.
- **What it survives.** If the first call could not be posted when the channel opened, the task posts it, once the channel has been open for five minutes (`FIRST_CALL_GRACE_PERIOD`): the channel is saved before its opening invites the responders and posts the call, and a run in between would otherwise post it twice. For a P3 that call waits for office hours, like its reminders, and is still made up to four days after the channel opened. When the call made on a priority change cannot be posted, it is recorded as due in the cache (`commander_call_due:<incident id>`), and the task makes it in the same way; the reminders and the escalation then run from it.
- **Slack refusing a post.** Each call or reminder is attempted at most once per interval, whether Slack accepted it or not (`commander_call_attempt:<incident id>` in the cache): the P3 interval for a P3, the reminder interval otherwise. A post that Slack refuses is logged as a warning; only unexpected failures are logged as errors. An escalation message that Slack refuses is logged as an error, once: it is not attempted again, and the channel never says the incident was escalated.
- **Runs that overlap.** One run handles an incident at a time, and a run that waited more than five minutes is dropped, so runs that pile up behind a restarted worker send nothing twice. The escalation is recorded before the on-call is notified: if the message cannot be posted afterwards, the on-call is not notified again. An archived channel is left out.
- **One PagerDuty incident per escalation.** Its key holds the incident id and the time of the call being escalated. PagerDuty rejects a key that an open incident already has, so an incident called for anew and escalated again while the first page is unresolved would otherwise page nobody.
- **A P4 or a P5 needs no Commander.** It has no channel, so no call is made. If it is raised to P1 to P3 later, the call comes with its channel and the delays run from the call. If an incident is lowered to P4 or P5 while nobody has taken the role, the reminders and the escalation stop. Raised again to P1 to P3, still without a Commander, it is called for again, and the delays run from that new call.
- **A P3 raised to P1 or P2.** Raised from a priority that is not escalated to one that is, still without a Commander, the incident is called for again, and the delays run from that new call. Without it the delay would run from the call made when it was a P3: from hours ago, past what the task follows, so nobody would be paged, or from minutes ago, so it would be escalated at once. A change between two priorities that are escalated, as P2 to P1, makes no new call.

The condition is the missing Commander, not Datadog nor the route: the message does not say how the incident was declared, and an incident declared by a person that has no Commander gets the call, its reminders and its escalation too. It does not ask for the impacts or for the customer and seller references, which no modal changes after the declaration.

## Known limits

- **An incident left without its channel or its ticket.** The task that creates them runs again three times, then gives up and logs an error. After that, only another call with the same `dedup_key` completes the incident: a monitor that does not re-notify, or an incident declared without a key, stays incomplete until someone notices the error.
- **A ticket never linked to its channel.** When the channel still cannot be opened on the last run of the task, the ticket is created without it. A later call with the same `dedup_key` can then create the channel, but not link it to the ticket, which already exists: the ticket has no bookmark in the channel, no link in its announcement, and no remote link to Slack.
- **A duplicate Jira issue is still possible below FireFighter.** python-jira retries a request by itself when the connection breaks or Jira answers 429 or 503, within one attempt; and the guard assumes Jira's search shows a new issue within 150 seconds.
- **An escalation recorded but not sent** (the worker stopped between the mark and the notification) is not retried: the reminders go on.
- **A cache that loses the escalation mark** of a call whose escalation message was never saved escalates that call again with the same PagerDuty key: while the first PagerDuty incident is open, PagerDuty rejects it and two errors are logged.
- **A task that cannot be queued**, when the broker is down, is logged at error level and does not fail the declaration. The same repair applies.
- **A failure while saving the impacts** is logged and does not fail the declaration: the incident then has no impacts, and its channel and ticket are still created.
- **The read API.** The category of an incident gains a `default` and an `escalate_to_oncall` field in every answer, and so two columns in the exports that ask for every field. The export with a frozen list of columns is unchanged.

## Order

1. The points above are settled. The restriction by source address is decided but still has to be put in place, by the owners of the layer in front of FireFighter.
2. Extract the Jira step (no behaviour change), then the Jira reporter fallback. Done: #433, #434.
3. Change the route: complete incident, accepted fields, replacement rules. Done: #435, #436.
4. The ownership message. Done: #437.
5. Set up Datadog, and opt in one or two P3 monitors before any P1.
